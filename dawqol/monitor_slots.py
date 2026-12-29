"""Which copies of the plugin "dawqol Monitor" a DAW has, on which channel each one sits, and which one the meters follow. The window with the
meters and the loader both ask here, so what the page shows is what the meters hear.

It only gets bytes; who reads them from Windows is in backends/monitor_windows.py. Everything in them comes from another program."""
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .monitor_shared import HEAD, KNOWN, SLOTS, read, slot_at

LONGEST = 80  # letters of a channel's name
EARLY = 1.0  # seconds in which a DAW may still say where a new copy sits
NUMBER = re.compile(r"\d+-")  # a track's own in Live, which has it in the name: "6-Drums"
SAID = {bit: {"name": "channel"}.get(name, name) for name, bit in KNOWN.items()}


@dataclass(frozen=True)
class Copy:
    owner: int  # its program, and its number in there
    instance: int  # when it took its slot. With the owner, that's only ever this one
    name: str  # its channel's
    place: str  # "main" is the Master or Main, "other" any other track. "unknown", or "early" while the DAW may still say it
    live: bool  # it's in Live
    number: int = field(default=0, compare=False)  # the channel's, as the DAW counts them


def copies(raw: Optional[bytes], ours: Callable[[int, int], bool], now: int, second: int, before: Sequence[Copy] = ()) -> List[Copy]:
    """The copies in what shared() has read.
         ours    asks whether a program, by its number and when it started, is the DAW that this is about
         now     by the clock that the plugin has too, which ticks this often in a second
         before  what the last look gave: a copy that's just being written counts as it was then"""
    if raw is None or len(raw) < slot_at(SLOTS) or not raw.startswith(HEAD):
        return []
    found: List[Copy] = []
    for number in range(SLOTS):
        slot = read(raw[slot_at(number):slot_at(number + 1)])
        owner, instance = slot["owner"], slot["instance"]
        if not owner or slot["state"] != 2 or not ours(owner & 0xFFFFFFFF, slot["started"]):
            continue
        if slot["names"] % 2:
            found += [each for each in before if (each.owner, each.instance) == (owner, instance)]
            continue
        said = {name: slot[name] for bit, name in SAID.items() if slot["known"] & bit}
        name, live = _tidy(said.get("channel", "")), slot["host"].startswith("Ableton Live")
        found.append(Copy(owner, instance, name, _place(said, name, live, (now - instance) / second), live, said.get("index", 0)))
    return found


def _tidy(name: str) -> str:
    return " ".join("".join(letter if letter.isprintable() else " " for letter in name).split())[:LONGEST].rstrip()


def _place(said: Dict[str, Any], name: str, live: bool, age: float) -> str:
    """Live says which channel is Main, and gives every channel its kind. In a big Set that can take half a minute. FL's Master is its number 1, whatever
    somebody calls it; behind its bridge every copy has that number, and no name."""
    if said.get("main") == 1:
        return "main"
    if said.get("kind") or live and ("index" in said or "main" in said):
        return "other"
    if said.get("index") == 1:
        return "main" if name else "unknown"
    if "index" in said or "main" in said:
        return "other"
    return "early" if live or age < EARLY else "unknown"


def chosen(there: Sequence[Copy], picked: str, before: Optional[Copy]) -> Optional[Copy]:
    """The one that the meters follow: on the channel that somebody picked, else on the Master or Main, else one whose place nobody knows. Never one on
    another track: that would show a part of the song as if it were all of it. A picked name is always another track's: the Master's or Main's own
    copy may have the same one ("Master", "Main"), and is the one without a pick."""
    def one(fit: Iterable[Copy]) -> Optional[Copy]:  # of two that are alike the one from before, else the older one
        return min(fit, key=lambda each: (before is None or (each.owner, each.instance) != (before.owner, before.instance), each.instance, each.owner), default=None)

    if picked:
        same = [each for each in there if each.name == picked and each.place != "main"]
        moved = [each for each in there if each.live and each.place != "main" and NUMBER.sub("", each.name, 1) == NUMBER.sub("", picked, 1)]
        if same or len({each.name for each in moved}) == 1:
            return one(same or moved)
    return one(each for each in there if each.place == "main") or one(each for each in there if each.place == "unknown")


def wanted(place: Dict[str, Any], key: str) -> Tuple[bool, str]:
    """What this computer listens to: whether everything that Windows plays counts when a DAW can't be heard by itself, and the channel that somebody
    picked for this DAW, "" for the Master or Main."""
    hear = place.get("hear")
    hear = hear if isinstance(hear, dict) else {}
    return hear.get("everything") is True, hear[key] if isinstance(hear.get(key), str) else ""
