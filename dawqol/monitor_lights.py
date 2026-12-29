"""Whether FL Studio and Live have found the plugin "dawqol Monitor". Each of them keeps a list of the plugins that it knows, and here both are
only read.

What it says about each: "" that DAW isn't on this computer, "no" it hasn't found the plugin yet, "found", or "unknown": its list can't be read
right now, or it doesn't look like any that we know."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Dict, Optional, Tuple

from .backends.fl_windows import data_folder
from .backends.live_windows import theme_folders
from .backends.monitor_plugin_windows import BUNDLE, LIBRARY, folder
from .checks import open_quietly

NUMBER = "3b1e8680-768a-4a34-8b39-e80138c8372a"  # the plugin's own, for ever
NOTE = re.compile(r"^ps_file_(?:filename_\d+=(.*?)|guid_\d+=\{(.*?)\})\s*$", re.M)  # FL's, about each file of a plugin. The number comes once FL has had a closer look
NAMED = re.compile(rb': info: Plugin scanner database: "([^"\r\n]+)"\r?\n')
FOUND = """SELECT m.path FROM plugins p JOIN plugin_modules m ON m.module_id = p.module_id JOIN plugin_domains d ON d.module_id = m.module_id
           WHERE p.dev_identifier = ? AND p.enabled = 1 AND p.scanstate = 1 AND m.scanstate = 1 AND d.enabled = 1"""
MOST = 16 * 1024 ** 2  # of a log

_notes: Dict[str, Tuple[tuple, bool]] = {}  # of each of FL's: how it was when it was read, and whether it's about our plugin
_logs: Dict[Path, Tuple[int, str]] = {}  # of each of Live's: how much of it was read, and the list that it named last


def lights(inside: bool = True) -> Tuple[str, str]:
    """FL Studio's and Live's. inside False: the plugin isn't there, so neither can have found it. Then it only says which of them is on this
    computer, and reads nothing in them, as the Loader page promises."""
    if not inside:
        return "no" if data_folder() else "", "no" if theme_folders() else ""
    notes, cache = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    in_live = ""
    if theme_folders():
        in_live = live(Path(notes, "Ableton"), Path(cache, "Ableton", "Live Database")) or "no" if notes and cache else "unknown"
    return fl(data_folder(), folder() / BUNDLE / LIBRARY), in_live


def fl(data: Optional[Path], library: Path) -> str:
    """data: where FL keeps what belongs to this person. None: there's no FL. library: the plugin's own file."""
    if not data:
        return ""
    lists, unread = data / "Presets" / "Plugin database" / "Installed", False
    for place in (lists / "Effects" / "VST3", lists / "Generators" / "VST3"):  # the second one has what FL couldn't tell
        try:
            notes = [each for each in os.scandir(place) if each.name.lower().endswith(".nfo")]
        except FileNotFoundError:
            continue
        except OSError:
            unread = True
            continue
        for note in notes:
            try:
                if _is_ours(note, library):
                    return "found"
            except OSError:
                unread = True
    return "unknown" if unread else "no"


def _is_ours(note: os.DirEntry, library: Path) -> bool:
    about = note.stat()
    now = about.st_mtime_ns, about.st_size, library
    was, ours = _notes.get(note.path, (None, False))
    if was != now:
        with open_quietly(note.path) as file:
            text = file.read().decode("utf-8", "replace").lower()
        ours = any(path == str(library).lower() or number == NUMBER for path, number in NOTE.findall(text))
        _notes[note.path] = now, ours
    return ours


def live(notes: Path, cache: Path) -> str:
    """notes: where every version of Live has its log, which names the list. cache: where that usually is. "": no Live has ever run here."""
    try:
        logs = sorted(notes.glob("Live */Preferences/Log.txt"), key=lambda path: path.stat().st_mtime)
        if not logs:
            return ""
        base = Path(_named(logs[-1]) or cache / "none")
        if not base.is_file():
            base = max(cache.glob("Live-plugins-*.db"), key=lambda path: path.stat().st_mtime)
        # What an open Live has just found is only in the file beside it. Without that file nobody writes, and then SQLite must not leave its own two there
        how = "?mode=ro" if os.path.exists(f"{base}-wal") else "?mode=ro&immutable=1"
        with closing(sqlite3.connect(base.as_uri() + how, uri=True, timeout=.2)) as db:
            found = db.execute(FOUND, (f"device:vst3:audiofx:{NUMBER}",)).fetchall()
    except (OSError, ValueError, sqlite3.Error):
        return "unknown"
    return "found" if any(isinstance(path, str) and os.path.exists(path) for path, in found) else "no"


def _named(log: Path) -> str:
    read, named = _logs.get(log, (0, ""))
    length = log.stat().st_size
    if length < read:
        read, named = 0, ""
    if length > read:
        with open(log, "rb") as file:
            file.seek(max(read, length - MOST))
            new = file.read(length - file.tell())
        for name in NAMED.findall(new):
            named = name.decode("utf-8", "replace")
        read = length - len(new) + new.rfind(b"\n") + 1  # Live may still be writing the last line
    _logs[log] = read, named
    return named
