"""Which key does what. Knows nothing about Windows and Macs: backends/keys_windows.py and keys_macos.py press the keys.

A combination is written as "Ctrl+Shift+Alt+KeyH", with the modifiers in that order. The last part is
a place on the keyboard, named like in browsers (KeyboardEvent.code). Actions in shortcuts.json can
also end in a character, like "Ctrl+S": then it's the key that types it, wherever that is.

On a Mac Ctrl means Command and Alt means Option, in both DAWs and in what people set up. The few actions
that have other keys there say so with "mac", where "Control" is the key that a Mac calls that.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from .config import Config
from .daws import DawSpec
from .system import MAC

MODIFIERS = ("Ctrl", "Shift", "Alt")
MACS = ("Control", *MODIFIERS)

# Places on the keyboard and what they send: PC scan codes, with 0xE000 for the extended ones.
PLACES = {
    "Escape": 0x01, "Minus": 0x0C, "Equal": 0x0D, "Backspace": 0x0E, "Tab": 0x0F, "BracketLeft": 0x1A,
    "BracketRight": 0x1B, "Enter": 0x1C, "Semicolon": 0x27, "Quote": 0x28, "Backquote": 0x29, "Backslash": 0x2B,
    "Comma": 0x33, "Period": 0x34, "Slash": 0x35, "Space": 0x39, "IntlBackslash": 0x56,
    "NumpadMultiply": 0x37, "NumpadSubtract": 0x4A, "NumpadAdd": 0x4E, "NumpadDecimal": 0x53,
    "NumpadDivide": 0xE035, "NumpadEnter": 0xE01C,
    "Home": 0xE047, "ArrowUp": 0xE048, "PageUp": 0xE049, "ArrowLeft": 0xE04B, "ArrowRight": 0xE04D,
    "End": 0xE04F, "ArrowDown": 0xE050, "PageDown": 0xE051, "Insert": 0xE052, "Delete": 0xE053,
    **{f"Key{letter}": code for letter, code in zip("QWERTYUIOP", range(0x10, 0x1A))},
    **{f"Key{letter}": code for letter, code in zip("ASDFGHJKL", range(0x1E, 0x27))},
    **{f"Key{letter}": code for letter, code in zip("ZXCVBNM", range(0x2C, 0x33))},
    **{f"Digit{digit}": code for digit, code in zip("1234567890", range(0x02, 0x0C))},
    **{f"Numpad{digit}": code for digit, code in zip("7894561230", (0x47, 0x48, 0x49, 0x4B, 0x4C, 0x4D, 0x4F, 0x50, 0x51, 0x52))},
    **{f"F{number}": code for number, code in zip(range(1, 25), (*range(0x3B, 0x45), 0x57, 0x58, *range(0x64, 0x6F), 0x76))},
}

ACTIONS = json.loads((Path(__file__).parent / "shortcuts.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Press:
    modifiers: FrozenSet[str]
    key: str  # a place, or one character
    repeat: bool = False  # keep going while the key is held
    does: str = ""  # one of MONITOR's: the loader does that itself, and nothing is pressed


MONITOR = {"show": "monitor-show", "ghost": "monitor-ghost", "freeze": "monitor-freeze"}  # Audio Monitor's own keys, api/monitoring.py's SHORTCUTS


def parse(keys: Any, known: Tuple[str, ...] = MODIFIERS) -> Optional[Tuple[FrozenSet[str], str]]:
    """Only ever one key with Ctrl, Shift and Alt. Nothing dawqol.com sends can press more than that."""
    if not isinstance(keys, str):
        return None
    *modifiers, key = keys.split("+")
    if [name for name in known if name in modifiers] != modifiers:
        return None
    if key in PLACES or (len(key) == 1 and key.isprintable() and key != " "):
        return frozenset(modifiers), key
    return None


def combination(modifiers, place: str) -> str:
    return "+".join([name for name in MODIFIERS if name in modifiers] + [place])


def types_text(combination: str) -> bool:
    """Whether a text field would do something with it. Function keys and Ctrl or Alt combinations don't type, but Option does."""
    modifiers, key = parse(combination) or (frozenset(), "")
    return not modifiers & ({"Ctrl"} if MAC else {"Ctrl", "Alt"}) and not re.fullmatch(r"F\d+", key)


def for_daw(config: Config, spec: DawSpec, version: str) -> Dict[str, Press]:
    """What to press for each combination that's set up for this DAW. Skips what it doesn't understand."""
    mine = config.shortcuts.get(spec.key)
    if not config.shortcuts_on or not isinstance(mine, dict):
        return {}
    groups = (config.actions or ACTIONS).get(spec.key, {}).get("groups", {})
    actions = {name: action for group in groups.values() for name, action in group.items()}
    result = {}
    for trigger, does in mine.items():
        action = actions.get(does)
        pressed = parse(action["mac"], MACS) if MAC and action and "mac" in action else parse(action["keys"] if action else does)
        if not parse(trigger) or not pressed:
            continue
        modifiers, key = pressed
        if action and not modifiers and re.fullmatch("[A-Z]", key) and _needs_shift(config, spec, version, action):
            modifiers = frozenset({"Shift"})
        result[trigger] = Press(modifiers, key, bool(action and action.get("repeat")))
    return result


def for_monitor(given: Any) -> Dict[str, Press]:
    """Audio Monitor's own keys, {"show": "Ctrl+Alt+KeyM", ...}: those that parse and have Ctrl or Alt in them, so that they never type
    into a field. Of two on the same keys the first one counts, as on the server."""
    result: Dict[str, Press] = {}
    if not isinstance(given, dict):
        return result
    for name, does in MONITOR.items():
        parsed = parse(given.get(name))
        if parsed and parsed[1] in PLACES and parsed[0] & {"Ctrl", "Alt"}:
            result.setdefault(combination(*parsed), Press(parsed[0], parsed[1], False, does))
    return result


def _needs_shift(config: Config, spec: DawSpec, version: str, action: dict) -> bool:
    """Both DAWs can turn letters into notes. Then Shift tells them that it's a shortcut after all.

    Live takes Shift in both cases, since version 12. FL Studio only while letters play notes.
    """
    if spec.key == "live":
        return version.isdigit() and int(version) >= 12
    return config.fl_typing_keyboard and action.get("shift") is True


# Keys that say something about the keyboard they're on: only full-size ones have a number pad (a Mac's Fn and Return say NumpadEnter,
# so that one doesn't count), and only ISO ones the key beside the left Shift (on a Mac the one below Escape, see keys_macos.py).
TELLING = {**dict.fromkeys((place for place in PLACES if place.startswith("Numpad") and place != "NumpadEnter"), "pad"), "IntlBackslash": "iso"}


def keyboard_names(products: Iterable[Any]) -> List[str]:
    """What keyboards call themselves, like "Keychron K6", for the Shortcuts page: at most four and no doubles. Reads no more of products
    than that, since each one is a device to open."""
    names: List[str] = []
    for name in products:
        name = name.strip()[:60].strip() if isinstance(name, str) else ""
        if name and name.isprintable() and name not in names:
            names.append(name)
            if len(names) == 4:
                break
    return names
