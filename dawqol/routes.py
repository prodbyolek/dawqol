"""Which way FL Studio's and Live's sound takes, as they noted it themselves: through Windows, or past it with an ASIO driver, where nobody
else hears it. FL keeps its driver in the registry, Live writes its own into its log. Nothing is changed in either."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

FL_KEY = r"HKCU\Software\Image-Line"
ASIO_KEY = r"HKLM\SOFTWARE\ASIO"
THROUGH = ("fl studio asio", "flexasio")  # these two play through Windows all the same
MOST = 16 * 1024 ** 2  # of a log
DRIVER, OUTPUT = b": info: Audio In Out: Driver Type: ", b": info: Audio In Out: Output Device: "
FAR = 1000  # bytes from the one to the other, at most


@dataclass(frozen=True)
class Route:
    kind: str = ""  # "windows", "past" (ASIO), "none", or "" when nothing tells
    driver: str = ""


Registry = Callable[[str], Tuple[Dict[str, str], List[str]]]


def registry(path: str) -> Tuple[Dict[str, str], List[str]]:
    """The texts in a key, and the names of the keys in it. Both are empty when it isn't there."""
    import winreg

    root, _, rest = path.partition("\\")
    try:
        with winreg.OpenKey({"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}[root], rest) as key:
            keys, values, _ = winreg.QueryInfoKey(key)
            texts = {name: value for name, value, _ in (winreg.EnumValue(key, at) for at in range(values)) if isinstance(value, str)}
            return texts, [winreg.EnumKey(key, at) for at in range(keys)]
    except OSError:
        return {}, []


def fl_route(version: str, read: Registry = registry) -> Route:
    """version: 2026, or 21. In the registry they're 26 and 21."""
    number = int(version or 0) % 2000 or max((int(name[10:]) for name in read(FL_KEY)[1] if re.fullmatch(r"FL Studio \d+", name)), default=0)
    device = read(rf"{FL_KEY}\FL Studio {number}\Devices\Audio output")[0].get("Device name", "")
    driver = re.sub(r"^\d", "", device)  # what kind it is
    if not driver:
        return Route()
    if driver.lower() in THROUGH:
        return Route("windows", driver)
    names = read(ASIO_KEY)[1]
    past = driver in names or any(read(rf"{ASIO_KEY}\{name}")[0].get("Description") == driver for name in names)
    return Route("past" if past else "windows", driver)


_known: Dict[Path, Tuple[int, float, Route]] = {}  # of a log: how much of it was read, and what it said then, for a DAW that began at that time


def live_route(version: str, since: float, folder: Optional[Path] = None) -> Route:
    """version: 12. since: when this Live was started. It goes on in the same log every time, so what's older doesn't count."""
    if folder is None:
        if not os.environ.get("APPDATA"):
            return Route()
        folder = Path(os.environ["APPDATA"]) / "Ableton"
    try:
        path = max(folder.glob(f"Live {version}*/Preferences/Log.txt"), key=lambda path: path.stat().st_mtime, default=None)
        if not path:
            return Route()
        read, began, route = _known.get(path, (0, since, Route()))
        length = path.stat().st_size
        if length < read or began != since:
            read, route = 0, Route()
        if length > read:
            with open(path, "rb") as file:
                file.seek(max(0, length - MOST, read))
                new = file.read(length - file.tell())
            found, done = _driver(new, since)
            route = found or route
            read = length - len(new) + done
        _known[path] = read, since, route
        return route
    except OSError:
        return Route()


def _driver(new: bytes, since: float) -> Tuple[Optional[Route], int]:
    """What the last lines about it say, and up to where nobody needs to look again: Live may still be writing the last ones."""
    whole = new.rfind(b"\n") + 1
    at = new.rfind(DRIVER, 0, whole)
    if at < 0:
        return None, whole
    line = new.rfind(b"\n", 0, at) + 1
    try:
        if datetime.fromisoformat(new[line:at].decode("ascii")).timestamp() < since:
            return None, whole
    except (ValueError, OSError, OverflowError):
        return None, whole
    output = new.find(OUTPUT, at, min(whole, at + FAR))
    kind, driver = (new[start + len(what):new.index(b"\n", start)].decode("utf-8", "replace").strip() if start >= 0 else "" for start, what in ((at, DRIVER), (output, OUTPUT)))
    if kind == "No Audio" or driver == "No Device":
        route = Route("none")
    elif kind == "ASIO":
        route = Route("windows" if driver.lower() in THROUGH else "past", driver)
    else:
        route = Route("windows" if kind == "MME/DirectX" else "", driver)
    return route, whole if output >= 0 else line
