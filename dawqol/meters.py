"""The one list of Audio Monitor's meters, options and themes, as the loader reads it. It's api/meters.json: the server and the page have the
same one, and tools/native/make.py builds the measuring library with it.

Every value is a number: a switch is 0 or 1, a choice is its place among the choices. Settings hold only what differs from the defaults."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, Tuple

_HERE = Path(__file__).resolve()
_PLACES = (_HERE.with_name("meters.json"), _HERE.parent.parent / "api" / "meters.json")  # packed into the loader, and in the project
LIST: dict = json.loads(next(path for path in _PLACES if path.is_file()).read_text(encoding="utf-8"))
METERS: Tuple[str, ...] = tuple(meter["key"] for meter in LIST["meters"])
OPTIONS: Dict[str, dict] = {option["key"]: option for option in LIST["options"]}
THEMES: Dict[str, dict] = {theme["key"]: theme for theme in LIST["themes"]}


def limits(option: dict) -> Tuple[float, float]:
    """The lowest and the highest value it can have."""
    if option["kind"] in ("range", "colour"):  # a colour is 0xRRGGBB, or -1 for the theme's own
        return option["min"], option["max"]
    return 0, len(option.get("choices", "01")) - 1


def value(settings: dict, key: str) -> float:
    """What somebody set, moved into its range. The default when they set nothing, or something that's no number."""
    option, given = OPTIONS[key], settings.get(key)
    if isinstance(given, bool) or not isinstance(given, (int, float)) or not math.isfinite(given):
        return option["default"]
    low, high = limits(option)
    return min(max(given, low), high)


def measuring(settings: dict) -> Dict[str, float]:
    """Every option that the measuring library acts on. The others are for the painting."""
    return {key: value(settings, key) for key, option in OPTIONS.items() if option["in"] == "dqm"}
