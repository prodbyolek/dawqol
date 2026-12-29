"""Catch plugin: which plugins FL Studio and Ableton Live have open right now, for the Discord page.

The page asks {"type": "plugins", "do": "catch", "ask"} through dawqol.com, and the answer goes back to the tab that asked:
{"type": "plugins", "step": "answer", "ask", "ok", "open", "why"}. Each entry in "open" is {"daw": "fl" or "live", "where": the DAW
and its version, "name": the plugin's name as its window has it (whole words, at most 60 characters), "known": whether dawqol's list
has it, "category", "maker", "version", "kind": "effect", "instrument" or "", "logo": a file in site/logos or "", "found": whether
the DAW's own list of plugins on this computer has it}. FL Studio first, then the window in front, at most 30. "why" is "" with
plugins, "none" without, "mac" when only FL Studio has plugins open on a Mac, which has no names for them, and "error".

Like the tracker it reads only the DAWs' own windows, and a window that isn't a plugin's (FL's TPluginForm may be named after a
sample) only with a plugin's whole name from the list. It also reads the DAWs' own lists of plugins on this computer without
changing them: FL Studio's plugin database (.nfo files) and Live's Live-plugins-*.db, read-only and without waiting for Live.
Nothing is kept.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .backends import Window
from .checks import open_quietly
from .config import Config
from .daws import find_daws
from .plugins import PluginDatabase, built_in_list, clean_title, compact
from .system import MAC

log = logging.getLogger("dawqol.catch")
OWN = "dawqol own"  # how api/own_plugins.py names the makers of somebody's own plugins in the list from dawqol.com
MOST = 30  # entries in one answer
LONGEST = 60  # characters of a name, as api/store.py takes them
KINDS = {"instr": "instrument", "audiofx": "effect"}  # the third part of a dev_identifier in Live's database
FL_KINDS = {"1": "effect", "2": "instrument"}  # ps_file_type_0 in FL's .nfo files
SUBCATEGORIES = {  # a VST3 plugin's sub-categories -> a category of dawqol's list: the first part that fits counts
    "instrument": (("synth", "synth"), ("piano", "keys"), ("drum", "drums"), ("sampler", "sampler")),
    "fx": (("reverb", "reverb"), ("delay", "delay"), ("eq", "eq"), ("dynamics", "compressor"), ("distortion", "saturation"),
           ("modulation", "modulation"), ("filter", "filter"), ("analyzer", "metering"), ("spatial", "width"), ("pitch shift", "pitch"),
           ("restoration", "cleanup"), ("mastering", "mastering")),
}
NAMED = re.compile(rb': info: Plugin scanner database: "([^"\r\n]+)"\r?\n')  # how Live's Log.txt says which database it uses
MOST_LOG = 16 * 1024 * 1024  # bytes at the end of a Log.txt that are read for it
LIVE_LIST = ("SELECT name, vendor, version, dev_identifier, subcategories FROM plugins WHERE enabled = 1 AND scanstate = 1"
             " ORDER BY dev_identifier LIKE 'device:vst3:%', name")  # VST3 last: of a plugin that's there twice, that one counts
_nfos: Dict[str, tuple] = {}  # an .nfo file -> ((when it changed, its size), what it says)


class Catcher:
    """Looks when a page asks. command() comes on the link's thread; the answer goes out through tell(), which link.py sets."""

    def __init__(self, list_windows: Callable[[], List[Window]], lookups: Optional[Callable[[str], Optional[Dict[str, dict]]]] = None, mac: bool = MAC):
        self._list_windows, self._lookups, self._mac = list_windows, lookups or default_lookups, mac
        self._lock = threading.Lock()
        self.tell: Callable[[dict], None] = lambda message: None
        self.configure(None)

    def configure(self, config: Optional[Config]) -> None:
        """The settings from dawqol.com, without the makers of somebody's own plugins: those name a plugin the way its person wants
        friends to see it, and a catch says what's on the window."""
        data = config.plugins if config and config.plugins else built_in_list()
        data = {**data, "makers": {maker: groups for maker, groups in data["makers"].items() if not maker.startswith(OWN)}}
        self._database = PluginDatabase(config.custom_plugins if config else {}, data)

    def command(self, message: dict) -> None:
        """{"do": "catch", "ask"}. It looks on a thread of its own, and the connection goes on meanwhile."""
        if message.get("do") == "catch" and type(message.get("ask")) is int:
            threading.Thread(target=self.catch, args=(message["ask"],), name="catch", daemon=True).start()

    def catch(self, ask: int) -> None:
        with self._lock:  # one at a time
            try:
                answer = {"ok": True, **self.look()}
            except Exception:
                log.exception("Could not catch a plugin")
                answer = {"ok": False, "open": [], "why": "error"}
        self.tell({"type": "plugins", "step": "answer", "ask": ask, **answer})

    def look(self) -> dict:
        database, pairs, fl_on_mac, lists = self._database, [], False, {}
        for daw in find_daws(self._list_windows()):
            if self._mac and daw.spec.key == "fl":
                fl_on_mac = True
                continue
            for window in daw.windows:
                if any(window.title.lower().startswith(native) for native in daw.spec.native):
                    continue  # the DAW's own windows, and dawqol's meters
                plugin, sure = database.identify(window.title), daw.is_plugin_window(window)
                if window.window_class and not sure and (not plugin or not plugin.known or compact(plugin.name) != compact(clean_title(window.title))):
                    continue  # as in tracker.py: only a plugin's whole name from the list, so a sample's name stays private
                if plugin is None or not (plugin.known or sure):
                    continue
                name = cut(plugin.name)
                if not name:
                    continue
                if daw.spec.key not in lists:
                    lists[daw.spec.key] = self._lookup(daw.spec.key)
                hit = lists[daw.spec.key].get(simple(name)) or {}
                pairs.append((window.focused, {
                    "daw": daw.spec.key, "where": daw.full_name, "name": name, "known": plugin.known,
                    "category": plugin.category if plugin.known else hit.get("category") or plugin.category,
                    "maker": plugin.maker or hit.get("maker", ""), "version": hit.get("version", ""), "kind": hit.get("kind", ""),
                    "logo": database.logo(plugin) if plugin.known else "", "found": bool(hit)}))
        pairs.sort(key=lambda pair: (pair[1]["daw"] != "fl", not pair[0], pair[1]["known"], pair[1]["name"].casefold()))
        found, seen = [], set()
        for _, entry in pairs:
            if (entry["daw"], simple(entry["name"])) not in seen:
                seen.add((entry["daw"], simple(entry["name"])))
                found.append(entry)
        return {"open": found[:MOST], "why": "" if found else "mac" if fl_on_mac else "none"}

    def _lookup(self, daw: str) -> Dict[str, dict]:
        try:
            return self._lookups(daw) or {}
        except Exception:  # a list that can't be read only means less to say
            log.exception("Could not read the plugins that %s knows", daw)
            return {}


def simple(name: str) -> str:
    """Letters and digits in lower case: how names are compared with the DAWs' lists."""
    return "".join(character for character in name.lower() if character.isalnum())


def cut(name: str, longest: int = LONGEST) -> str:
    """At most longest characters, ending with a whole word: site/discord.js cuts names the same way."""
    return name if len(name) <= longest else re.sub(r"\s+\S*$", "", name[:longest + 1])[:longest]


def category_of(subcategories: str) -> str:
    """dawqol's category for a VST3 plugin's sub-categories, like "Fx|Reverb": "reverb". "" when none fits."""
    head, *parts = subcategories.lower().split("|")
    words = SUBCATEGORIES.get(head.strip(), ())
    return next((category for part in parts for word, category in words if part.strip().startswith(word)), "")


def fl_list(installed: Optional[Path]) -> Dict[str, dict]:
    """What FL Studio's plugin database says of the plugins it found (<its data>/Presets/Plugin database/Installed): a simple() name
    -> {"maker", "version": "", "kind", "category": ""}. FL keeps no versions, and no maker or kind of a plugin it never looked at closely."""
    found: Dict[str, dict] = {}
    if not installed:
        return found
    for folder in ("Effects", "Generators"):
        for path in sorted((installed / folder).glob("*/*.nfo")):
            try:
                stat = path.stat()
                if _nfos.get(str(path), (None, ""))[0] != (stat.st_mtime_ns, stat.st_size):
                    with open_quietly(str(path)) as file:
                        _nfos[str(path)] = (stat.st_mtime_ns, stat.st_size), file.read(64 * 1024).decode("utf-8", "replace")
                text = _nfos[str(path)][1]
            except OSError:
                continue
            values = dict(line.partition("=")[::2] for line in text.lstrip("\ufeff").splitlines() if "=" in line)
            name, maker = values.get("ps_name", "").strip(), values.get("ps_file_vendorname_0", "").strip()
            if not name:
                continue
            kind = FL_KINDS.get(values.get("ps_file_type_0", "").strip()) or ("effect" if folder == "Effects" else "")
            entry = {"maker": maker[:LONGEST], "version": "", "kind": kind, "category": ""}
            for key in (simple(name), simple(name[len(maker):]) if maker and name.lower().startswith(maker.lower() + " ") else ""):
                if key:
                    found.setdefault(key, entry)
    return found


def live_list(base: Optional[Path]) -> Dict[str, dict]:
    """What Live's plugin database says: a simple() name -> {"maker", "version", "kind", "category"}, the last two only of VST3s."""
    found: Dict[str, dict] = {}
    if not base:
        return found
    how = "?mode=ro" if os.path.exists(f"{base}-wal") else "?mode=ro&immutable=1"  # immutable: without a -wal file nothing writes to it now
    try:
        db = sqlite3.connect(base.as_uri() + how, uri=True, timeout=.2)
        try:
            rows = db.execute(LIVE_LIST).fetchall()
        finally:
            db.close()
    except (OSError, ValueError, sqlite3.Error):
        return found
    for name, vendor, version, identifier, subcategories in rows:
        parts, key = str(identifier or "").split(":"), simple(str(name or ""))
        if len(parts) < 3 or parts[0] != "device" or not key:
            continue
        vst3 = parts[1] == "vst3"
        found[key] = {"maker": str(vendor or "").strip()[:LONGEST], "version": str(version or "").replace(",", ".")[:20] if vst3 else "",
                      "kind": KINDS.get(parts[2], ""), "category": category_of(str(subcategories or "")) if vst3 else ""}
    return found


def named_in(log: Path) -> str:
    """The plugin database that a Log.txt of Live's names last, or ""."""
    with open(log, "rb") as file:
        file.seek(max(0, log.stat().st_size - MOST_LOG))
        found = NAMED.findall(file.read())
    return found[-1].decode("utf-8", "replace") if found else ""


def live_base(notes: Path, cache: Path, named: Callable[[Path], str]) -> Optional[Path]:
    """The plugin database of the Live that ran last: the one its Log.txt names, else the newest Live-plugins-*.db, else None."""
    try:
        logs = sorted(notes.glob("Live */Preferences/Log.txt"), key=lambda path: path.stat().st_mtime)
        said = named(logs[-1]) if logs else ""
        if said and Path(said).is_file():
            return Path(said)
        bases = sorted(cache.glob("Live-plugins-*.db"), key=lambda path: path.stat().st_mtime)
        return bases[-1] if bases else None
    except (OSError, ValueError):
        return None


def default_lookups(daw: str) -> Dict[str, dict]:
    """The DAW's own list of plugins on this computer. Only on Windows: nobody has looked for a Mac's yet."""
    appdata, local = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    if MAC or sys.platform != "win32" or not (appdata and local):
        return {}
    if daw == "fl":
        from .backends.fl_windows import data_folder  # Windows only
        data = data_folder()
        return fl_list(data / "Presets" / "Plugin database" / "Installed" if data else None)
    if daw == "live":
        return live_list(live_base(Path(appdata) / "Ableton", Path(local) / "Ableton" / "Live Database", named_in))
    return {}
