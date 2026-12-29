"""What a Mac's owner allows once in System Settings, so that dawqol sees the DAW and can press keys in it: the words for each step, as their
macOS has them. The window with them is in app.py.

Up to macOS 27.2 that's one switch. Since 27.3 people choose between single apps, which is enough for the status and Live's themes, and
everything, which shortcuts need. No app may ask for either, they have to add it themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence, Tuple

NOTHING, SOME, ALL = "", "some", "all"  # what backends/mac.py's allowed() says
LEVELS = (NOTHING, SOME, ALL)
CHOICE = (27, 3)  # the first macOS with the choice
MOST_STEPS = 4
SEE, PRESS, DONE = "Let dawqol see your DAW", "Let dawqol press keys", "All set"
HEADLINES = {SEE: 0, PRESS: 48, DONE: 96}  # how far down they are in login-mac.png: branding/loader-mac.html
FULL = ("Click Override System Protections.", "Click OK in all five red parts, then the button below them.")


@dataclass(frozen=True)
class Help:
    title: str
    why: str
    steps: Tuple[str, ...] = ()


def enough(has: str, keys: bool) -> bool:
    return has == ALL or has == SOME and not keys


def help_for(version: Tuple[int, ...], has: str, keys: bool, daws: Sequence[str]) -> Help:
    """keys: whether somebody uses shortcuts. daws: the ones on this Mac."""
    if enough(has, keys):
        return Help(DONE, "Your Mac lets dawqol see your DAW now." if has == SOME else "Your Mac lets dawqol see your DAW and press keys in it now.")
    if version < CHOICE:
        return Help(SEE, "Your Mac wants you to allow this once. Your Discord status, shortcuts and themes need it.", (
            "Click the button. If your Mac asks something, click Open System Settings there too.", "Turn on the switch next to dawqol."))
    if keys:
        warned = "Your Mac shows five red warnings then, as for every app that presses keys."
        if has == SOME:
            return Help(PRESS, f"Shortcuts need a little more than your status and themes. {warned}", (
                "Click the button, then dawqol in the list, then −.", "Click +, dawqol and Add.", *FULL))
        return Help(SEE, f"Your Discord status, shortcuts and themes need it once. {warned}", ("Click the button, then +, dawqol and Add.", *FULL))
    names = " and ".join(daws or ("FL Studio", "Ableton Live"))
    return Help(SEE, "Your Mac wants you to allow this once. Your Discord status and themes need it.", (
        "Click the button, then +, dawqol and Add.", f"Click Choose Apps and add {names}.",
        f"Set {'it' if len(daws) == 1 else 'both'} to Always, then click Done."))
