"""What Audio Monitor says about hearing: on the bar in a few words, on dawqol.com in a sentence that names the reason and what helps."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Sequence

from .monitor_slots import Copy
from .routes import Route

if TYPE_CHECKING:  # it brings the measuring library along, which the loader itself has no use for
    from .dqm import Heard

NAMES = {"fl": "FL Studio", "live": "Live"}  # in sentences
LAST = {"fl": "Master", "live": "Main track"}  # where all of its sound comes by
PLUGIN, EVERYTHING = 2, 3  # what the meters show, as dqm counts it
UNCALLED, RUNS, OFF, EXPORTS = 1, 2, 3, 4  # and what the plugin does

HEARD, PLAYS = .0001, .001  # peaks: ours, and Windows' own meter for the DAW
RECENT = 2.0  # s: so long it's still hearing in a pause
SURE = 2.0  # s in which Windows' meter moves and nothing comes here
GONE = 3.0  # s without Windows' sound service, or without a listener that runs
IN_FRONT = 5.0  # s with the DAW in front, before anything is wrong: behind something else, FL may let go of its audio device
HELD = {OFF: 2.0, EXPORTS: 1.0}  # s of that before it's said: both DAWs switch the plugin off and on again around an export, and most exports take no time
FULL, NONE = .98, .005  # its volume in Windows' mixer


@dataclass(frozen=True)
class Words:
    state: str
    by: str
    short: str  # on the bar
    sentence: str
    fix: str  # which help the page shows


class Ear:
    """Asked a few times a second. It never says that something is wrong because it's silent: it always knows why."""

    def __init__(self, key: str) -> None:
        self._name, self._last = NAMES[key], LAST[key]
        self.by_itself = True  # Windows gives the DAW's own sound, as far as anybody knows
        self._then: tuple = ()  # what it was like when that turned out to be wrong
        self._words = Words("starting", "", "", f"Listening for {self._name}", "")
        self._plugin, self._since = 0, 0.0  # what the plugin does, and since when
        self._at: Optional[float] = None  # when it was asked the last time
        self._heard = -math.inf  # when something came
        self._followed: Optional[tuple] = None  # the last copy that the meters followed
        self._ran = self._served = 0.0  # when the listener and Windows' sound service ran
        self._opened = self._off = False  # whether Windows' mixer has it muted
        self._unheard = 0.0  # s in which Windows' meter moved and nothing came
        self._source = 0  # where what's heard came from last time: Windows' meter, or the plugin (PLUGIN)
        self._reason, self._front = "", 0.0  # why nothing comes, and how long the DAW was in front with that

    def look(self, heard: Heard, route: Route, in_front: bool, now: float, copy: Optional[Copy] = None, there: Sequence[Copy] = (), output: str = "") -> Words:
        """copy: the one of the plugin that the meters follow. there: all of them in this DAW. output: what Windows calls its usual one."""
        if self._at is None:
            self._at = self._ran = self._served = now
        passed, self._at = now - self._at, now
        if heard.step == 3:
            self._ran, self._opened = now, True
        if heard.service:
            self._served = now
        off = bool(heard.muted or heard.volume < NONE)
        if off != self._off:
            self._off, self._unheard = off, 0.0
        if heard.source != self._source:  # what didn't come before was something else's
            self._source, self._unheard = heard.source, 0.0
        followed = (copy.owner, copy.instance) if copy else None
        if followed and followed != self._followed:  # what came before was another copy's, or Windows': a silent one is said at once
            self._followed, self._heard = followed, -math.inf
        if heard.our_peak > HEARD:
            self._heard, self._unheard = now, 0.0
        elif heard.source != PLUGIN and heard.their_peak > PLAYS and (off or heard.their_peak * heard.volume > 2 * HEARD):  # else it's too quiet to come here
            self._unheard += passed
        if not self.by_itself and self._then != self._now(heard, route):
            self.by_itself, self._ran, self._unheard = True, now, 0.0  # worth another try
        reason = self._why(heard, route, off)
        if self.by_itself and heard.service and (reason == "past" or reason == "refused" and heard.source != PLUGIN):
            self.by_itself, self._then = False, (route, heard.sessions > 0, heard.step == -1)

        if heard.plugin != self._plugin:
            self._plugin, self._since = heard.plugin, now
        if now - self._heard <= RECENT or heard.plugin in (RUNS, EXPORTS) or heard.plugin == UNCALLED and reason != "none":
            reason = ""
        if reason != self._reason:
            self._reason, self._front = reason, 0.0
        elif in_front:
            self._front += passed
        if now - self._since >= HELD.get(heard.plugin, 0) and (copy or heard.source != PLUGIN):  # without a copy it's just being let go
            self._words = self._say(heard, route, copy, there, output or "this computer")
        return self._words

    def _now(self, heard: Heard, route: Route) -> tuple:
        never = self._then[2]  # Windows won't give it, whatever the DAW does
        return route, self._then[1] if never else heard.sessions > 0, never

    def _why(self, heard: Heard, route: Route, off: bool) -> str:
        if not heard.sessions and route.kind in ("none", "past"):
            return route.kind
        if self._unheard >= SURE:
            return "off" if off else "refused"
        return "refused" if self._at - self._ran >= GONE else ""

    def _say(self, heard: Heard, route: Route, copy: Optional[Copy], there: Sequence[Copy], output: str) -> Words:
        name, recent, here = self._name, self._at - self._heard <= RECENT, heard.plugin in (UNCALLED, RUNS)
        fix, hearing = ("off", "The plugin looks switched off: hearing {} instead") if heard.plugin == OFF else ("", "Hearing {}")
        if heard.plugin == EXPORTS:
            return Words("quiet", "plugin", "", f"{name} is exporting", "")
        if heard.source == EVERYTHING:
            return Words("hearing", "everything", "", hearing.format(f"everything on {output}"), fix) if recent else Words("quiet", "everything", "", f"Nothing plays on {output}", fix)
        if recent and heard.source == PLUGIN:
            return Words("hearing", "plugin", "", f"Hearing the dawqol plugin {self._where(copy, name)}", "")
        if recent:
            low = heard.volume < FULL
            return Words("hearing", "system", "", hearing.format(name) + (". It's turned down in Windows' volume mixer, so the meters read too low." if low else ""), fix or ("volume" if low else ""))
        if not here and self._at - self._served >= GONE:
            return Words("deaf", "", "Windows' sound has stopped", "Windows' sound service has stopped. The meters go on by themselves when it runs again.", "")
        if self._reason and self._front >= IN_FRONT:
            wrong = self._wrong(route, copy, there, fix)
            if wrong:
                return wrong
        if not self._opened and not here:
            return Words("starting", "", "", f"Listening for {name}", "")
        return Words("quiet", "plugin" if here else "system", "", f"{name} is quiet", fix)

    def _where(self, copy: Copy, daw: str) -> str:
        """Where this copy sits, as it's said in a sentence that names the DAW here, or has named it before (then it's "")."""
        if copy.place == "main":
            return "on " + (f"{daw}'s " if daw else "its ") + self._last
        if copy.name:
            return f"on “{copy.name}”" + (f" in {daw}" if daw else "")
        return f"in {daw or 'it'}"

    def _wrong(self, route: Route, copy: Optional[Copy], there: Sequence[Copy], fix: str) -> Optional[Words]:
        """Why nothing comes, and what helps."""
        name, reason = self._name, self._reason
        if reason == "none":
            return Words("deaf", "", f"{name} has no audio device on", f"{name} has no audio device on. Pick one in its audio settings.", "device")
        if reason == "off":
            return Words("deaf", "", f"{name} is muted in Windows", f"Can't hear {name}: it's muted in Windows' volume mixer.", "volume")
        if fix:
            return Words("deaf", "", f"{name}'s dawqol plugin is switched off", f"Can't hear {name}: the dawqol plugin {self._where(copy, '') if copy else 'in it'} is switched off. Switch it on there.", fix)
        if any(each.place != "other" for each in there):
            return None  # it's in the right place, or may be
        others = [each.name for each in there]
        if not others:
            add = f"Add the dawqol plugin to the {self._last}."
        elif len(others) == 1 and others[0]:
            add = f"The dawqol plugin is on “{others[0]}”: add it to the {self._last} too, or pick that one on dawqol.com."
        else:
            add = f"The dawqol plugin is only on other tracks: add it to the {self._last} too, or pick one of them on dawqol.com."
        if reason == "past":
            sentence = f"Can't hear {name}: it plays {f'through {route.driver} (ASIO), ' if route.driver else ''}past Windows. {add}"
        else:
            sentence = f"Windows doesn't give dawqol {name}'s sound on this computer. {add}"
        return Words("deaf", "", f"Can't hear {name}: add the dawqol plugin", sentence, "plugin")
