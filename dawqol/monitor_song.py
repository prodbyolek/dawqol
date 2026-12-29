"""Where the DAW's song is, as the plugin "dawqol Monitor" says it: bar and beat, where bars begin, and a clock. Without Qt, for
monitor_readouts.py and the bar. Positions are in quarter notes, as VST3 has them, and times in ns by dqm's clock."""
import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

PLAYING, LOOPING = 1 << 1, 1 << 2  # VST3's ProcessContext: kPlaying, kCycleActive
MUSIC, TEMPO, BAR, LOOP, SIGNATURE = 1 << 9, 1 << 10, 1 << 11, 1 << 12, 1 << 13  # kProjectTimeMusicValid, kTempoValid, kBarPositionValid, kCycleValid, kTimeSigValid
NEEDED = MUSIC | TEMPO | BAR | SIGNATURE
UNITS = (1, 2, 4, 8, 16, 32)
MOST_BARS = 64
TINY = 1e-9  # quarter notes that floats may be off by
WOBBLE = .05  # s of the song that a moment may be off where the one before said it would be (foresees)


@dataclass(frozen=True)
class Song:
    tempo: float  # quarter notes a minute
    beats: int  # 6 of 8: beats 6, unit 8
    unit: int
    position: float  # quarter notes from the song's start, at `at`
    bar: float  # quarter notes where that position's bar began
    at: int  # dqm's clock, ns
    playing: bool
    looping: bool
    loop_from: float  # quarter notes, while it loops
    loop_to: float


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def song_of(slot: Dict[str, Any], to_ns: Callable[[int], int]) -> Optional[Song]:
    """The song of a slot as monitor_shared.read() gives it. to_ns turns the plugin's ticks into dqm's clock. None: VST3's flags don't say
    tempo, time signature, position and bar, `seq` is odd because it was being written, or a number can't be."""
    flags = slot.get("flags", 0)
    if slot.get("seq", 1) % 2 or flags & NEEDED != NEEDED:
        return None
    tempo, beats, unit, position, bar = (slot.get(key) for key in ("tempo", "beats", "unit", "song", "bar"))
    if not (_number(tempo) and 1 <= tempo <= 1000 and isinstance(beats, int) and 1 <= beats <= 64 and unit in UNITS and _number(position) and _number(bar)):
        return None
    start, end = slot.get("loop_from"), slot.get("loop_to")
    looping = bool(flags & LOOPING and flags & LOOP) and _number(start) and _number(end) and end - start > TINY
    return Song(float(tempo), beats, unit, float(position), float(bar), int(to_ns(slot.get("at_time", 0))), bool(flags & PLAYING), looping,
                float(start) if looping else 0.0, float(end) if looping else 0.0)


def position_at(song: Song, ns: int) -> float:
    """By the tempo while it plays, and back to loop_from at loop_to while it loops; the same position while it doesn't. A song that's
    past the loop already plays on, as DAWs do."""
    if not song.playing:
        return song.position
    position = song.position + (ns - song.at) * song.tempo / 60e9
    if song.looping and song.position < song.loop_to <= position:
        position = song.loop_from + (position - song.loop_from) % (song.loop_to - song.loop_from)
    return position


def foresees(last: Song, song: Song) -> bool:
    """Whether `song` is where `last` said it would be by then: the same tempo, time signature, loop and transport, at the same place give
    or take WOBBLE. The plugin dates each block when the DAW calls it, and FL calls a buffer's blocks of 1 to 213 frames right after each
    other, so the newest one is a few ms ahead or behind. Not modulo the loop's length: a loop that went round within the wobble may count
    as a jump, which costs one look's bar lines; foreseen, it would have stretch() number the bars before it from after it."""
    same = (last.tempo, last.beats, last.unit, last.playing, last.looping, last.loop_from, last.loop_to) == (
        song.tempo, song.beats, song.unit, song.playing, song.looping, song.loop_from, song.loop_to)
    return same and abs(position_at(last, song.at) - song.position) < WOBBLE * song.tempo / 60


def stretch(song: Optional[Song], before: Optional[Song], start: int) -> int:
    """Where the stretch of play that `song` is in began, in ns on dqm's clock as `song` dates it: where Play was pressed, the song jumped,
    its tempo or loop changed, or its loop went round. `before` is the moment before it, and `start` what this said then. 0 while it
    doesn't play. A start that's kept moves as far as `song` is off where `before` said (foresees' wobble): bar_lines() lays bars out
    from `song`, so the bar that began with the stretch is then where it began."""
    if not song or not song.playing:
        return 0
    if before is None:
        return song.at
    if not before.playing:  # Play was pressed in between, where it stood
        begun = song.at - (song.position - before.position) * 60e9 / song.tempo
        return round(begun) if before.at <= begun <= song.at else song.at
    if not foresees(before, song):
        return song.at
    off = round((song.position - position_at(before, song.at)) * 60e9 / song.tempo)  # ns that `song` is ahead of where `before` said
    if before.looping and before.position < before.loop_to <= before.position + (song.at - before.at) * before.tempo / 60e9:
        return round(before.at + (before.loop_to - before.position) * 60e9 / before.tempo) - off  # it went round in between
    return start - off if start else song.at


def _bar_of(song: Song, position: float, per_bar: float) -> int:
    """The number of the bar that begins at a position, from 1."""
    return round(song.bar / per_bar) + round((position - song.bar) / per_bar) + 1


def bar_beat(song: Song, ns: int) -> Tuple[int, int]:
    """Both from 1. A beat is the time signature's unit: an eighth in 6/8."""
    per_bar, per_beat = song.beats * 4 / song.unit, 4 / song.unit
    since = position_at(song, ns) - song.bar
    whole = math.floor(since / per_bar + TINY)
    beat = math.floor((since - whole * per_bar) / per_beat + TINY)
    return round(song.bar / per_bar) + whole + 1, min(max(beat, 0), song.beats - 1) + 1


def bars(song: Song, since: int, until: int) -> List[Tuple[int, int]]:
    """(ns, bar number) of each bar that begins after `since` and by `until`, MOST_BARS at most. Where a loop goes back to a bar's
    beginning, that bar begins there."""
    if not song.playing or until <= since:
        return []
    per_bar, quarter = song.beats * 4 / song.unit, 60e9 / song.tempo  # quarter notes in a bar, and ns in a quarter note
    wraps = song.looping and song.position < song.loop_to
    found: List[Tuple[int, int]] = []
    at, position = float(since), position_at(song, since)
    for _ in range(4 * MOST_BARS):  # a loop that has no bar line in it goes round without one
        if len(found) == MOST_BARS:
            break
        ahead = song.bar + (math.floor((position - song.bar) / per_bar + TINY) + 1) * per_bar
        if wraps and ahead > song.loop_to - TINY:
            at, position = at + (song.loop_to - position) * quarter, song.loop_from
            if at > until:
                break
            if abs((position - song.bar) / per_bar - round((position - song.bar) / per_bar)) < 1e-6:
                found.append((round(at), _bar_of(song, position, per_bar)))
            continue
        at, position = at + (ahead - position) * quarter, ahead
        if at > until:
            break
        found.append((round(at), _bar_of(song, position, per_bar)))
    return found


def clock(seconds: float) -> str:
    """"0:07", "1:23", "1:02:03"."""
    minutes, whole = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{whole:02d}" if hours else f"{minutes}:{whole:02d}"
