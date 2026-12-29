"""Audio Monitor's readouts, worked out without Qt for the bar and the page: when a playback has ended and what its line in Recents says
(work-in-progress/monitor/plans/1-contracts.md, section L), the streaming words, and ear rest. The child asks every frame. Its lines have
no `id`, `daw` and `project`, which the host adds. The streaming words are the page's (site/monitor/streaming.js) word for word."""
import math
import time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

from .monitor_song import Song, bar_beat, foresees

SHORTEST = 20  # seconds: a shorter playback leaves no line (ours, after research/6-new-features.md)
WHOLE = 60  # seconds: a shorter one is "this part", as is one during which the song loops
EVERY = 2  # seconds between two lines so far
KEPT_EVERY = 1_000_000_000  # ns between two of the song's moments that a playback keeps, for where its lights came on
MOST_MOMENTS = 4000  # of them: more than an hour. The oldest go
CLIPPING, PEAK, PHASE, BASS, DC = 1, 2, 4, 8, 16  # dqm's lights
SIGNS = (("clipping", CLIPPING, "Clip"), ("peak", PEAK, "Peak"), ("phase", PHASE, "Phase"), ("bass", BASS, "Bass"))  # DC is only on the page
LIGHTS = (("clipping", CLIPPING, "clip_at"), ("peak", PEAK, "peak_at"), ("phase", PHASE, "phase_at"), ("bass", BASS, "bass_at"), ("dc", DC, "dc_at"))
MODES = ("peak", "limiter", "down")
AS_IS = 0.5  # dB: less than this is "as is"
MINUS = "\u2212"
EAR_REST = (0, 45, 60, 90)  # minutes, for readouts.ear_rest's choices. 0: "Off"
LOUD = -50.0  # LUFS momentary: what ear rest counts as sound
QUIET = 600  # seconds below that in a row start ear rest over
SNOOZE = 900  # seconds of sound
LONGER = 180  # minutes of sound from which it's a longer break


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _db(value: Any) -> Optional[float]:
    """Tenths of a dB, or None for what's no number. Never "-0.0"."""
    return round(float(value), 1) + 0.0 if _finite(value) else None


def _count(value: Any) -> int:
    return int(value) if _finite(value) else 0


def _seconds(numbers: Any) -> float:
    return float(numbers.playback_seconds) if _finite(numbers.playback_seconds) else 0.0


def _sound(numbers: Any, seconds: float) -> dict:
    """What a line says of the sound itself, a playback's or a file's."""
    return {"integrated": _db(numbers.integrated), "max_shortterm": _db(numbers.max_shortterm), "lra": _db(numbers.lra) if seconds >= WHOLE else None,
            "max_true_peak": _db(numbers.max_true_peak), "plr": _db(numbers.plr), "clips": _count(numbers.clips), "clip_peak": _db(numbers.clip_peak),
            "lights": _count(numbers.lights), "bass_loss": _db(numbers.bass_loss), "dc": _db(numbers.dc)}


def file_line(numbers: Any) -> dict:
    """A file's line, as the Export check measures it at once (dqm.measure): contract L's numbers, `where` in seconds only. The host adds its
    "id", "began" and "file"."""
    seconds, lit = _seconds(numbers), _count(numbers.lights)
    where = {name: {"seconds": round(float(getattr(numbers, field)), 1)} for name, light, field in LIGHTS
             if lit & light and _finite(getattr(numbers, field, -1)) and getattr(numbers, field) >= 0}
    return {"kind": "export", "seconds": round(seconds, 1), **_sound(numbers, seconds), "where": where}


class Playbacks:
    """dqm's playbacks, frame by frame, into lines. One ends when dqm says it has, also where a new one begins at once or the rate changed."""

    def __init__(self, wall: Callable[[], float] = time.time) -> None:
        self._wall = wall
        self._began = 0  # dqm's playback_began of the one that's open. 0: none
        self._last: Any = None  # its last numbers while it played
        self._at = 0.0  # when it began, in seconds since 1970
        self._lit = 0
        self._where: Dict[str, Dict[str, Any]] = {}
        self._moments: List[Song] = []  # the song as the plugin said it during the one that's open, oldest first: see _keep
        self._looped = False
        self._said: Optional[int] = None  # dqm's clock at its last line so far
        self._forgotten = 0  # dqm's playback_began of one that counts for nothing

    @property
    def looped(self) -> bool:
        """Whether the song looped during the playback that runs, or the last one."""
        return self._looped

    def forget(self) -> None:
        """The one that's open leaves no line, and what's left of it counts for nothing: the sound is another DAW's now."""
        if self._began:
            self._forgotten, self._began, self._last = self._began, 0, None

    def see(self, numbers: Any, now: int, song: Optional[Song]) -> Tuple[Optional[dict], Optional[dict]]:
        """(a finished line, the line so far). The first only for a playback of at least SHORTEST seconds, the second at most every
        EVERY seconds while one plays, and None while nothing does."""
        began = int(numbers.playback_began) if _finite(numbers.playback_began) else 0
        playing = bool(numbers.playing) and began > 0 and began != self._forgotten
        finished = self._end() if self._began and (not playing or began != self._began) else None
        if not playing:
            return finished, None
        if not self._began:
            self._began, self._at, self._lit, self._where, self._looped, self._said = began, self._wall() - (now - began) / 1e9, 0, {}, False, None
            self._moments = []
        self._last = numbers
        self._looped = self._looped or bool(song and song.looping)
        if song:
            self._keep(song)
        self._light(numbers, song)
        if self._said is not None and now - self._said < EVERY * 1e9:
            return finished, None
        self._said = now
        return finished, self._line(numbers)

    def _keep(self, song: Song) -> None:
        """The song's moments during the playback: one every KEPT_EVERY, and each that the one before didn't foresee (a jump, another tempo
        or loop, a stop). From the newest of them before a light's beginning, the song's way there is known, also round a loop."""
        last = self._moments[-1] if self._moments else None
        foreseen = last is not None and foresees(last, song)
        if not foreseen or song.at - last.at >= KEPT_EVERY:
            self._moments = [*self._moments[-(MOST_MOMENTS - 1):], song]

    def _light(self, numbers: Any, song: Optional[Song]) -> None:
        """Where each light came on, the moment it does: seconds into the playback, and bar and beat while the plugin says where the song is.
        dqm dates some back to where their trouble began, so it's from the song's moment before that. Never a bar before the first: a count-in."""
        new = _count(numbers.lights) & ~self._lit
        for name, light, field in LIGHTS:
            seconds = getattr(numbers, field, -1)
            if new & light and _finite(seconds) and seconds >= 0:
                self._where[name] = {"seconds": round(seconds, 1)}
                at = self._began + round(seconds * 1e9)
                moment = next((song for song in reversed(self._moments) if song.at <= at), self._moments[0] if self._moments else None)
                bar, beat = bar_beat(moment, at) if song and moment else (0, 0)
                if bar >= 1:
                    self._where[name].update(bar=bar, beat=beat)
        self._lit |= new

    def _end(self) -> Optional[dict]:
        last, self._began, self._last = self._last, 0, None
        return self._line(last) if last is not None and _finite(last.playback_seconds) and last.playback_seconds >= SHORTEST else None

    def finish(self) -> Optional[dict]:
        """The open playback's line now, as if dqm had said it ended, and what's left of it counts for nothing: the meters go. None for
        one under SHORTEST seconds, or when none is open."""
        if not self._began:
            return None
        began, line = self._began, self._end()
        self._forgotten = began
        return line

    def _line(self, numbers: Any) -> dict:
        seconds = _seconds(numbers)
        return {"kind": "play", "began": round(self._at, 1), "seconds": round(seconds, 1), "part": seconds < WHOLE or self._looped, **_sound(numbers, seconds),
                "where": dict(self._where)}


def _tenths(db: float) -> str:
    """"3.1": tenths of a dB, a half going up, as the page's toFixed does it."""
    return str(Decimal(abs(db)).quantize(Decimal("0.1"), ROUND_HALF_UP))


def row_name(row: Dict[str, Any]) -> str:
    """"Spotify", "Spotify Loud", "Apple Music": Normal goes without saying."""
    detail = row.get("detail")
    return f"{row['name']} {detail}" if detail and detail != "Normal" else row["name"]


def streaming_words(numbers: Any, row: Optional[Dict[str, Any]], ended: bool, part: bool) -> Tuple[str, str]:
    """("Spotify −3.1 dB", "Spotify turns this down 3.1 dB, so far") for the playback so far, or one that has ended. "as is" under 0.5 dB.
    ("", "") without a row or a number. A true peak of -inf is all the room there is."""
    peak = numbers.max_true_peak
    if not row or row.get("mode") not in MODES or not _finite(row.get("target")) or not _finite(row.get("ceiling")) or not _finite(numbers.integrated) \
            or not isinstance(peak, (int, float)) or math.isnan(peak):
        return "", ""
    from . import dqm  # it loads the library, which only the child has

    loud, top = round(float(numbers.integrated), 1), float(peak) if math.isinf(peak) else round(float(peak), 1)  # in tenths, as the line has them for the page
    change, quieter, limited = dqm.streaming(loud, top, float(row["target"]), row["mode"], float(row["ceiling"]))
    if math.isnan(change):
        return "", ""
    name, it, end = row_name(row), "this part" if part else "this", "" if ended else ", so far"
    if abs(change) < AS_IS:
        long = f"{'This part plays' if part else 'Plays'} {_tenths(quieter)} dB quieter than loud songs on {name}" if quieter >= AS_IS else f"{name} plays {it} as is"
        return f"{name} as is", long + end
    long = f"{name} turns {it} {'down' if change < 0 else 'up'} {_tenths(change)} dB"
    if quieter >= AS_IS:
        long += f", still {_tenths(quieter)} dB quieter than loud songs"
    if limited >= AS_IS:
        long += " and limits the peaks"
    return f"{name} {MINUS if change < 0 else '+'}{_tenths(change)} dB", long + end


class EarRest:
    """It counts time only: seconds of sound, momentary above -50 LUFS. QUIET seconds in a row below start it over."""

    def __init__(self, minutes: int) -> None:  # 0: off
        self._every = max(0, int(minutes)) * 60
        self._sound = self._quiet = 0.0
        self._due = float(self._every)

    def see(self, momentary: float, seconds: float) -> str:
        """The note's words when it comes due, else ""."""
        if not self._every or not _finite(seconds) or seconds <= 0:
            return ""
        if not (_finite(momentary) and momentary > LOUD):
            self._quiet += seconds
            if self._quiet >= QUIET:
                self._sound, self._due = 0.0, float(self._every)
            return ""
        self._sound, self._quiet = self._sound + seconds, 0.0
        if self._sound < self._due:
            return ""
        self._due = self._sound + self._every  # when nobody answers, a whole period later
        minutes = int(self._sound // 900) * 15
        hours, rest = divmod(minutes, 60)
        said = " ".join(part for part in (f"{hours} h" if hours else "", f"{rest} min" if rest else "") if part)
        return f"{'Longer break?' if minutes >= LONGER else 'Ear rest?'} {said} of sound"

    def snooze(self) -> None:
        """Again after SNOOZE seconds of sound."""
        self._due = self._sound + SNOOZE
