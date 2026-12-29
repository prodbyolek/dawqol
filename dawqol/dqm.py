"""The one door to dqm, the measuring library of Audio Monitor (native/dqm). Nothing else in Python calls it.

It hears one program, measures it, and draws the meters' curves and pictures into memory that a View or a Sheet keeps here.
What each function does stands in native/dqm/dqm.h. All of a Dqm belongs to one thread; only push() may come from another."""

from __future__ import annotations

import ctypes
import functools
import os
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from PySide6.QtGui import QColor, QImage

from .meters import METERS

API = 4
CLIPPING, PEAK, PHASE, BASS, DC = 1, 2, 4, 8, 16  # Audio Monitor's mix lights, the bits of Numbers.lights
PICTURES = ("spectrogram", "waveform", "stereo")  # the meters that have one. The others are curves or numbers
_POINTER, _INT, _INT64, _DOUBLE, _TEXT = ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_double, ctypes.c_char_p
_CALLS = {  # what each function gives, and what it takes
    "dqm_api": (_INT, []),
    "dqm_now": (_INT64, []),
    "dqm_names": (_TEXT, []),
    "dqm_new": (_POINTER, []),
    "dqm_free": (None, [_POINTER]),
    "dqm_set": (_INT, [_POINTER, _TEXT, _DOUBLE]),
    "dqm_get": (_DOUBLE, [_POINTER, _TEXT]),
    "dqm_push": (_INT, [_POINTER, _TEXT, _INT, _INT, _INT, _INT64, _INT]),
    "dqm_frame": (_INT, [_POINTER, _INT64, _POINTER, _INT]),
    "dqm_reset": (_INT, [_POINTER, _INT]),
    "dqm_view": (_INT, [_POINTER, _INT, _INT, _INT]),
    "dqm_bind": (_INT, [_POINTER, _INT, _POINTER, _INT]),
    "dqm_drop": (_INT, [_POINTER, _INT]),
    "dqm_head": (_INT, [_POINTER, _INT]),
    "dqm_colours": (_INT, [_POINTER, _INT, _INT, _POINTER, _INT]),
    "dqm_where": (_DOUBLE, [_POINTER, _INT, _DOUBLE]),
    "dqm_hz": (_DOUBLE, [_POINTER, _INT, _DOUBLE]),
    "dqm_points": (_INT, [_POINTER, _INT, _INT, _POINTER, _INT]),
    "dqm_freeze": (_INT, [_POINTER, _INT]),
    "dqm_draw": (_INT, [_POINTER, _INT, _INT, _POINTER, _INT, _INT, _INT, _INT, _INT, _DOUBLE, _POINTER, _INT]),
    "dqm_fill": (_INT, [_POINTER, _INT, _INT, _POINTER, _INT, _INT, _INT, _INT, _INT, _POINTER, _INT]),
    "dqm_shadow": (_INT, [_POINTER, _POINTER, _INT, _INT, _INT, _DOUBLE, _DOUBLE, ctypes.c_uint32]),
    "dqm_glow": (_INT, [_POINTER, _INT, _INT, _POINTER, _INT, _INT, _INT, _INT, _INT, _DOUBLE, _DOUBLE, _POINTER, _INT]),
    "dqm_file": (_INT, [_TEXT, _POINTER, _POINTER, _INT]),
    "dqm_hearing_names": (_TEXT, []),
    "dqm_hear": (_INT, [_POINTER, ctypes.c_uint32]),
    "dqm_deaf": (_INT, [_POINTER]),
    "dqm_heard": (_INT, [_POINTER, _POINTER, _INT]),
    "dqm_device": (_INT, [_POINTER, _INT, _TEXT, _INT]),
    "dqm_everything": (_INT, [_POINTER, _INT]),
    "dqm_follow": (_INT, [_POINTER, _TEXT, ctypes.c_uint64, ctypes.c_uint64]),
    "dqm_streaming": (_DOUBLE, [_DOUBLE, _DOUBLE, _DOUBLE, _INT, _DOUBLE, _POINTER]),
}
MODES = {"peak": 0, "limiter": 1, "down": 2}  # how a streaming service treats a quiet song, as api/monitor_platforms.json names it


class Missing(Exception):
    """The library isn't there, or it's another version than this file."""


@functools.lru_cache(maxsize=None)
def library(path: Optional[Path] = None) -> ctypes.CDLL:
    """In the loader it lies beside this file, in the project where tools/native/make.py builds it."""
    here = Path(__file__).resolve()
    places = [path] if path else [here.with_name("dqm.dll"), here.parent.parent / "build" / "native" / "dqm.dll"]
    found = next((place for place in places if place.is_file()), None)
    if not found:
        raise Missing(f"There's no measuring library at {places[-1]}. In the project, run tools/native/make.py")
    calls = ctypes.CDLL(str(found.resolve()))
    if calls.dqm_api() != API:  # before anything else: another version may not have all of the functions
        raise Missing(f"The measuring library at {found} is version {calls.dqm_api()}, not {API}. In the project, run tools/native/make.py")
    for name, (gives, takes) in _CALLS.items():
        call = getattr(calls, name)
        call.restype, call.argtypes = gives, takes
    return calls


def _record(names: str) -> type:
    return type("Record", (ctypes.Structure,), {"_fields_": [(name, _DOUBLE) for name in names.split(",")]})


NAMES = tuple(library().dqm_names().decode().split(","))


class Numbers(_record(",".join(NAMES))):
    """What the meters say right now. A level that isn't there yet is minus infinity."""


class Heard(_record(library().dqm_hearing_names().decode())):
    """How the listening goes. step: 0 it doesn't listen, 1 asks Windows, 2 opens, 3 runs, 4 tries again soon, -1 Windows refuses.
    error: Windows' number for what went wrong. sessions: how often the program plays in Windows right now, muted, volume and rate:
    of the one that counts. their_peak is what Windows' own meter for it says, our_peak what came here, both since the last question.
    service: 0 while Windows' sound service doesn't run. source, what the meters show: 0 nothing yet, 1 the program's sound from Windows, 2 the
    plugin, 3 everything. plugin: 0 none is followed, or it isn't there, 1 nobody calls it, 2 it runs, 3 it's switched off, 4 its DAW exports."""


def now() -> int:
    """The library's clock, in ns."""
    return library().dqm_now()


class Dqm:
    def __init__(self, calls: Optional[ctypes.CDLL] = None) -> None:
        self.calls = calls or library()
        self.handle = self.calls.dqm_new()
        if not self.handle:
            raise MemoryError("dqm")

    def close(self) -> None:
        if self.handle:
            self.calls.dqm_free(self.handle)
            self.handle = None

    def set(self, key: str, value: float) -> bool:
        """An option of api/meters.json, moved into its range. False: it isn't one that's measured with, or that's no number."""
        return self.calls.dqm_set(self.handle, key.encode(), value) == 0

    def get(self, key: str) -> float:
        return self.calls.dqm_get(self.handle, key.encode())

    def push(self, pcm: bytes, channels: int = 2, rate: int = 48000, at: int = 0, flags: int = 0) -> int:
        """Sound as floats, side by side, whose first frame was at that time. How many frames had room."""
        return self.calls.dqm_push(self.handle, pcm, len(pcm) // (4 * max(1, channels)), channels, rate, at, flags)

    def freeze(self, on: bool) -> bool:
        """Holds the Spectrum's last 3 s as part 2 of every Spectrum view, or lets go of it. False: no Spectrum is shown."""
        return self.calls.dqm_freeze(self.handle, int(on)) == 0

    def reset(self, what: int) -> bool:
        """1: integrated, LRA and the maxima start over, unless they're to be kept. 2: the held peaks."""
        return self.calls.dqm_reset(self.handle, what) == 0

    def frame(self, now: int) -> Numbers:
        """Works through all the sound that's older than 30 ms."""
        numbers = Numbers()
        self.calls.dqm_frame(self.handle, now, ctypes.byref(numbers), ctypes.sizeof(numbers))
        return numbers

    def hear(self, pid: int) -> None:
        """Listens to this program and its children from now on, and to no other."""
        if self.calls.dqm_hear(self.handle, pid) < 0:
            raise MemoryError("dqm")

    def deaf(self) -> None:
        """Stops that. It takes up to a second when Windows hangs, else a moment."""
        self.calls.dqm_deaf(self.handle)

    def heard(self) -> Heard:
        heard = Heard()
        self.calls.dqm_heard(self.handle, ctypes.byref(heard), ctypes.sizeof(heard))
        return heard

    def device(self, usual: bool = False) -> str:
        """The name of the output that the program plays on, as Windows shows it. Empty when it plays on none. usual: of the one that a program
        gets when it doesn't choose."""
        name = ctypes.create_string_buffer(800)
        self.calls.dqm_device(self.handle, usual, name, len(name))
        return name.value.decode("utf-8", "replace")

    def everything(self, on: bool) -> None:
        """Windows gives all that the usual output plays, instead of only the program's sound. The plugin still comes before it."""
        self.calls.dqm_everything(self.handle, on)

    def follow(self, memory: str = "", owner: int = 0, instance: int = 0) -> None:
        """The copy of the plugin whose sound comes before what Windows hears: the name of its memory, and whose it is there. Nothing: no copy at
        all. It counts until the next call, also when hear() is called again."""
        self.calls.dqm_follow(self.handle, memory.encode(), owner, instance)

    def view(self, meter: str, width: int, height: int) -> View:
        """One meter as it's drawn, in device pixels."""
        return View(self, meter, width, height)

    def colours(self, meter: str, which: int, argb: Sequence[int]) -> None:
        """One of a picture's sets, premultiplied. What's in the picture already gets them too."""
        self.calls.dqm_colours(self.handle, METERS.index(meter), which, (ctypes.c_uint32 * len(argb))(*argb), len(argb))

    def shadow(self, sheet: Sheet, size: float, strength: float, colour: int = 0x000000) -> None:
        """Lays a soft shadow under all that's in the picture. It reaches about `size` pixels, strength goes from 0 to 1, and colour is 0xRRGGBB."""
        self.calls.dqm_shadow(self.handle, sheet.at, sheet.stride, sheet.width, sheet.height, size, strength, colour & 0xFFFFFF)


class Sheet:
    """A picture that Qt and the library both draw into, in device pixels. It begins empty, unless its memory is somebody else's."""

    def __init__(self, width: int, height: int, at: int = 0) -> None:
        self.width, self.height, self.stride = width, height, 4 * width
        kind = ctypes.c_ubyte * (self.stride * height)
        self.memory = kind.from_address(at) if at else kind()
        self.at = ctypes.addressof(self.memory)
        self.image = QImage(memoryview(self.memory), width, height, self.stride, QImage.Format_ARGB32_Premultiplied)


def _table(colour: QColor, rows: Optional[Sequence[int]]) -> ctypes.Array:
    """One colour, or 256 by height from the view's top row down: ARGB, not premultiplied, as dqm_draw takes them."""
    values = list(rows) if rows else [colour.rgba()]
    return (ctypes.c_uint32 * len(values))(*values)


class View:
    """What a meter looks like at one size. Another size is another view. It belongs to its Dqm, and goes when that one is closed."""

    number = -1

    def __init__(self, owner: Dqm, meter: str, width: int, height: int) -> None:
        self.owner, self.meter, self.width, self.height = owner, meter, width, height
        self.number = owner.calls.dqm_view(owner.handle, METERS.index(meter), width, height)
        if self.number < 0:
            raise ValueError(f"There's no view of {meter} at {width} x {height}")
        self.sheet = Sheet(width, height) if meter in PICTURES else None  # the library writes there with every frame()
        self.picture: Optional[QImage] = self.sheet and self.sheet.image
        if self.sheet:
            owner.calls.dqm_bind(owner.handle, self.number, self.sheet.at, self.sheet.stride)

    def drop(self) -> None:
        if self.number >= 0 and self.owner.handle:
            self.owner.calls.dqm_drop(self.owner.handle, self.number)
        self.number = -1

    def __del__(self) -> None:  # the picture's memory goes now, and the library would still write there
        self.drop()

    def points(self, part: int = 0) -> List[Tuple[float, float]]:
        """A curve as it is now, in the view's pixels. Empty when it has none."""
        most = 2 * self.width + 2
        room = (_DOUBLE * (2 * most))()
        count = self.owner.calls.dqm_points(self.owner.handle, self.number, part, room, most)
        return list(zip(room[0:2 * count:2], room[1:2 * count:2]))

    @property
    def frozen(self) -> bool:
        """Whether part 2 holds a curve: what Dqm.freeze holds in a Spectrum."""
        room = (_DOUBLE * 2)()
        return self.owner.calls.dqm_points(self.owner.handle, self.number, 2, room, 1) > 0

    def draw(self, sheet: Sheet, x: int, y: int, part: int, thickness: float, colour: QColor, rows: Optional[Sequence[int]] = None) -> None:
        """Puts a curve into a picture, with the view's upper left corner at x, y. Nothing changes outside of the view. `rows` instead of
        the colour: 256 ARGB values, not premultiplied, one for each 256th of the view's height from its top row down."""
        table = _table(colour, rows)
        self.owner.calls.dqm_draw(self.owner.handle, self.number, part, sheet.at, sheet.stride, sheet.width, sheet.height, x, y, thickness, table, len(table))

    def fill(self, sheet: Sheet, x: int, y: int, part: int, colour: QColor, rows: Optional[Sequence[int]] = None) -> None:
        """The same for the area below a curve. The colour is as it would be at the view's top, and fades down to its bottom: each row's
        own, with `rows`."""
        table = _table(colour, rows)
        self.owner.calls.dqm_fill(self.owner.handle, self.number, part, sheet.at, sheet.stride, sheet.width, sheet.height, x, y, table, len(table))

    def glow(self, sheet: Sheet, x: int, y: int, part: int, thickness: float, strength: float, colour: QColor, rows: Optional[Sequence[int]] = None) -> None:
        """A soft light round a curve, to lie under it: `strength` 0 to 1 of the colour, reaching min(3 x thickness, 24) px further."""
        table = _table(colour, rows)
        self.owner.calls.dqm_glow(self.owner.handle, self.number, part, sheet.at, sheet.stride, sheet.width, sheet.height, x, y, thickness, strength, table, len(table))

    def head(self) -> int:
        """The newest column of a picture that's written round and round, or its newest row when it runs down."""
        return self.owner.calls.dqm_head(self.owner.handle, self.number)

    def where(self, hz: float) -> float:
        """Where a frequency is on its axis, in pixels. No number, when it has no such axis."""
        return self.owner.calls.dqm_where(self.owner.handle, self.number, hz)

    def hz(self, at: float) -> float:
        return self.owner.calls.dqm_hz(self.owner.handle, self.number, at)


def streaming(integrated: float, true_peak: float, target: float, mode: str, ceiling: float = -1.0) -> Tuple[float, float, float]:
    """What a streaming service does to a playback, for Audio Monitor: (change, quieter, limited) in dB. change is above 0 when it turns it up,
    quieter what it stays below the target, limited what a limiter takes off. All NaN while integrated isn't a number."""
    left = (_DOUBLE * 2)()
    change = library().dqm_streaming(integrated, true_peak, target, MODES[mode], ceiling, left)
    return change, left[0], left[1]


def measure(path: Path, stop: Optional[ctypes.c_int] = None) -> Optional[Numbers]:
    """All the numbers of a song on the disk, as one playback. None: `stop` became 1 meanwhile.
    ValueError: it's no WAV, AIFF, FLAC or MP3 with one or two channels, or it can't be read."""
    name, numbers = str(Path(path).absolute()), Numbers()
    if os.name == "nt" and len(name) > 250 and not name.startswith("\\\\"):
        name = "\\\\?\\" + name
    look = None if stop is None else ctypes.byref(stop)  # a c_int that's 0 counts as False
    got = library().dqm_file(name.encode("utf-8", "surrogatepass"), look, ctypes.byref(numbers), ctypes.sizeof(numbers))
    if got < 0:
        raise ValueError(f"{path} isn't a song that can be measured")
    return None if got else numbers
