"""Themes for FL Studio: writes their files, and has FL wear the one chosen on dawqol.com.

Works like skins.py does for Live: every choice there has a revision, FL follows each one once, and what you pick in FL
afterwards stays. All versions of FL share one folder of themes, in FL's user data folder. Ours go into its "dawqol"
folder, each with its wallpaper and the small picture that FL shows in its list.

A closed FL is dressed where it looks when it starts: "__current.flstheme" in that folder, the note colours in
"Note color presets/Auto saved.ncp" and the wallpaper in FL's settings. An open FL picks the theme in its own settings
(backends/fl_windows.py), and when that doesn't work, it gets the theme when it's closed, unless you picked another one
by then. What FL wore before the first theme from here, open or closed, is kept for "Back to the theme from before",
which waits until FL is closed. After going back, it's kept again with the next theme from here.

What the dashboard hears about it is in "report", like Live's, with "fls" instead of "lives". Its step is "waiting"
(why: "hidden", "busy", "picture" while the wallpaper can't be downloaded, or "open" while going back has to wait for FL
to close), "working", "done" (why "closed" when FL shows it at its next start) or "failed" (why "pick" when FL can't
be operated and you have to pick the theme yourself, or "folder" when its files can't be written).

Knows nothing about Windows: backends/fl_windows.py finds and operates FL.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import SITE, data_dir
from .skins import COLOUR, is_name

log = logging.getLogger(__name__)

POLL_SECONDS, SOON = 2.0, 0.5
TRIES = 4  # for what should work, but didn't
FOLDER = "dawqol"  # ours, in FL's Themes folder
CURRENT = "__current.flstheme"  # what FL wears when it starts
NOTES = Path("Note color presets", "Auto saved.ncp")  # its note colours when it starts, relative to "Settings"
MARK = (255, 0, 254)  # the colour of a theme's picture while it's being looked for in FL's list
AS_RGB = {"Selected", "TextColor"}  # every other colour is written the other way round
# Every key in the order FL writes them. (Number), [text], the others colours.
KEYS = [key for key in (
    "(Hue) (Saturation) (Lightness) (Contrast) (Text) Selected Highlight Mute Option StepEven StepOdd (Lightmode) (OverrideClips) "
    "TextColor " + " ".join(f"Meter{at}" for at in range(6)) + " " + " ".join(f"WaveClr{at} (WaveSpc{at})" for at in range(6)) + " "
    + " ".join(f"NoteColor{at}" for at in range(16)) + " " + " ".join(f"{part}Gridback ({part}GridCustom) ({part}GridContrast)" for part in ("PR", "PL", "EE"))
    + " (BackMode) [BackPicFilename] [BackHTMLFileName] BackColor").split()]
NAMES = {key.strip("()[]"): key[0] for key in KEYS}
LINE = re.compile(r"^\s*([A-Za-z]+\d*)\s*=(.*)$")
WALLPAPER = ("BackMode", "BackPicFileName", "BackColor", "CustomBackColor", "LastThemeFilename")  # FL's own settings


# ---------- Theme files ----------

def number_of(key: str, colour: str) -> int:
    """FL's number for a colour: signed, and always solid."""
    red, green, blue = (int(colour[at:at + 2], 16) for at in (1, 3, 5))
    first, third = (red, blue) if key in AS_RGB else (blue, red)
    value = 0xFF000000 | first << 16 | green << 8 | third
    return value - (1 << 32)


def colour_of(key: str, number: int) -> str:
    value = number & 0xFFFFFFFF
    first, green, third = value >> 16 & 255, value >> 8 & 255, value & 255
    red, blue = (first, third) if key in AS_RGB else (third, first)
    return f"#{red:02x}{green:02x}{blue:02x}"


def theme_text(values: Dict[str, Any], picture: str = "") -> str:
    """The whole file, laid out like FL's own: UTF-8 with a BOM and Windows line ends. What isn't there is left out,
    and a picture is a file name next to the theme or a path from FL's Themes folder."""
    lines = []
    for key, kind in NAMES.items():
        value = picture if key == "BackPicFilename" else values.get(key)
        if kind == "[":
            if isinstance(value, str) and value and not set(value) & set("\r\n"):
                lines.append(f"{key}={value}")
        elif kind == "(":
            if type(value) in (int, float, bool) and math.isfinite(value):
                rounded = round(float(value), 6)  # written like the page writes them, never as 1e-05
                lines.append(f"{key}={int(rounded) if rounded.is_integer() else f'{rounded:.6f}'.rstrip('0')}")
        elif isinstance(value, str) and COLOUR.fullmatch(value) and len(value) == 7:
            lines.append(f"{key}={number_of(key, value)}")
    return "﻿" + "\r\n".join(lines) + "\r\n"


def read_theme(text: str) -> Dict[str, Any]:
    """A theme file's colours and numbers, the colours as "#rrggbb"."""
    values: Dict[str, Any] = {}
    for line in text.lstrip("﻿").splitlines():
        found = LINE.match(line)
        kind = found and NAMES.get(found.group(1))
        if not kind or kind == "[":
            continue
        try:
            number = float(found.group(2).strip())
        except ValueError:
            continue
        values[found.group(1)] = colour_of(found.group(1), int(number)) if kind not in "([" else number
    return values


def notes_text(values: Dict[str, Any]) -> Optional[str]:
    """FL's list of note colours, or None when the theme doesn't have all 16."""
    colours = [values.get(f"NoteColor{at}") for at in range(16)]
    if not all(isinstance(colour, str) and COLOUR.fullmatch(colour) and len(colour) == 7 for colour in colours):
        return None
    return "".join(f"Color{at}=00{(colour[5:7] + colour[3:5] + colour[1:3]).upper()}\r\n" for at, colour in enumerate(colours))


def marker() -> bytes:
    """A PNG of 256 × 144 pixels in a colour that no theme's picture has."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(MARK) * 256 for _ in range(144))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 144, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def write(path: Path, data: bytes) -> None:
    """All at once, so that FL never sees half a file."""
    temporary = path.with_name("dawqol.tmp")
    temporary.write_bytes(data)
    for attempt in range(5):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:  # someone is reading it
            if attempt == 4:
                temporary.unlink()
                raise
            time.sleep(0.1)


def remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def sha256(data: Optional[bytes]) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def download(token: str, wanted: str) -> bytes:
    """A picture of one of your themes from dawqol.com, by its hash."""
    import urllib.request

    from .login import USER_AGENT, tls

    request = urllib.request.Request(f"{SITE}/connect/picture/{wanted}", headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30, context=tls()) as reply:
        return reply.read(8 * 1024 * 1024)


class PictureMissing(Exception):
    """A wallpaper or the picture for FL's list can't be downloaded right now."""


# ---------- FL's wardrobe ----------

class FlSkins:
    def __init__(self, fl, fetch: Callable[[str], bytes], path: Optional[Path] = None):
        """fl: what finds and operates FL (backends/fl_windows.py). fetch: a picture's bytes from its hash."""
        self.on_change: Callable[[], None] = lambda: None
        self._fl = fl
        self._fetch = fetch
        self._path = path or data_dir() / "fl_skins.json"
        # skin: {"revision", "name", "keep"}. themes: name -> {"values", "picture", "thumbnail"} of everything that's in FL because of us.
        # folders: Themes folder -> {"revision": the last one it followed, "by_hand", "worn": the last one of ours FL put on,
        #   "before": {"current", "notes", "settings"} from before the first one of ours, "files": name -> fingerprint,
        #   "unpicked": the colours FL wore when it couldn't be operated: it gets the theme once it's closed, if it still wears those}
        self._memory: Dict[str, Any] = {"skin": None, "themes": {}, "folders": {}}
        self._remember()
        self._offered: Optional[dict] = None
        self._resting = True
        self._folder: Optional[Path] = None
        self._blocked = False
        self._failures = 0
        self.report: Dict[str, Any] = {}
        self._tell()
        self._wake = threading.Event()
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="fl skins", daemon=True)

    # Called from other threads

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def rest(self, resting: bool) -> None:
        """While nobody is logged in, nothing happens here."""
        self._resting = resting
        self._wake.set()

    def offer(self, skin: dict) -> None:
        """What to wear: {"revision", "name", "values", "picture", "thumbnail", "keep"}. No name means the theme from before."""
        self._offered = skin
        self._wake.set()

    # The thread

    def _run(self) -> None:
        failing = False
        while not self._stopping:
            try:
                if not self._resting:
                    self.tick()
                failing = False
            except Exception:
                if not failing:
                    log.exception("FL themes don't work right now, will keep trying")
                failing = True
            self._wake.wait(SOON if self.report["why"] in ("hidden", "busy") else POLL_SECONDS)
            self._wake.clear()

    def tick(self) -> None:
        offered, self._offered = self._offered, None
        news = offered is not None and self._accept(offered)
        folder = self._fl.themes_folder() if self._fl.installed() else None
        if folder != self._folder or news:
            self._folder, self._blocked = folder, False
        skin = self._memory["skin"]
        if not folder or self._blocked:
            return self._tell("failed", "folder") if folder and skin else self._tell()
        try:
            self._update_files(folder)
        except PictureMissing:
            return self._tell("waiting", "picture") if skin else self._tell()
        except OSError as error:
            log.warning("Can't write into %s (%s)", folder, error)
            self._blocked = True
            return self._tell("failed", "folder") if skin else self._tell()
        if not skin:
            return self._tell()
        notes, windows = self._notes(folder), self._fl.running()
        if notes["revision"] == skin["revision"]:
            if notes["by_hand"] and skin["name"] and self._wears(folder, skin["name"]):
                notes.update(by_hand=False, unpicked=None)  # you picked it yourself
                self._save()
            if notes["unpicked"] is not None and not windows:
                return self._dress_closed(folder, picked=True)
            return self._tell(*(("failed", "pick") if notes["by_hand"] else ("done", "" if windows else "closed")))
        if not windows:
            return self._dress_closed(folder)
        if not skin["name"]:
            return self._tell("waiting", "open") if notes["before"] else self._followed(folder)
        why = self._fl.busy(windows[0])
        if why:
            return self._tell("waiting", why)
        self._wear_open(windows[0], folder)

    def _accept(self, offered: dict) -> bool:
        """Remember a new choice. Says whether it changes anything."""
        revision, name, values = offered.get("revision"), offered.get("name"), offered.get("values")
        pictures = [offered.get(key) for key in ("picture", "thumbnail")]
        keep = [each for each in offered.get("keep") or [] if is_name(each)]
        if (type(revision) is not int or not (name is None or is_name(name)) or not isinstance(values, dict)
                or not all(each is None or (isinstance(each, str) and re.fullmatch(r"[0-9a-f]{64}", each)) for each in pictures)):
            log.warning("Ignoring an FL theme that makes no sense")
            return False
        memory, skin = self._memory, {"revision": revision, "name": name, "keep": keep}
        if skin == memory["skin"]:
            return False
        if name is not None and (not memory["skin"] or memory["skin"]["revision"] != revision):
            memory["themes"][name] = {"values": values, "picture": pictures[0], "thumbnail": pictures[1]}
        memory["skin"], self._failures = skin, 0
        memory["themes"] = {each: theme for each, theme in memory["themes"].items() if each in keep or each == name}
        self._save()
        return True

    def _notes(self, folder: Path) -> dict:
        return self._memory["folders"].setdefault(os.path.normcase(folder), {
            "revision": None, "by_hand": False, "worn": "", "before": None, "files": {}, "unpicked": None})

    # Files

    def _paths(self, folder: Path, name: str) -> Dict[str, Path]:
        ours = folder / FOLDER
        return {"theme": ours / f"{name}.flstheme", "picture": ours / f"{name}.jpg", "thumbnail": ours / f"thm{name}.jpg"}

    def _text(self, name: str, theme: dict, current: bool = False) -> str:
        """The theme's file. In FL's own __current.flstheme, its wallpaper is a path from the Themes folder."""
        picture = theme["picture"] and (f"{FOLDER}\\{name}.jpg" if current else f"{name}.jpg")
        values = {**theme["values"], "BackMode": 0 if picture else 3}
        return theme_text(values, picture or "")

    def _update_files(self, folder: Path) -> None:
        """Puts every theme of ours into FL's folder, with its pictures, and takes away the ones deleted on dawqol.com."""
        notes, themes = self._notes(folder), self._memory["themes"]
        if themes:
            (folder / FOLDER).mkdir(parents=True, exist_ok=True)
        for name, theme in themes.items():
            paths, text = self._paths(folder, name), self._text(name, theme).encode("utf-8")
            if read(paths["theme"]) != text:
                write(paths["theme"], text)
            for kind in ("picture", "thumbnail"):
                wanted = theme[kind]
                if wanted and sha256(read(paths[kind])) != wanted:
                    write(paths[kind], self._download(wanted))
                elif not wanted:
                    remove(paths[kind])
            notes["files"][name] = self._fingerprint(folder, name)
        worn = notes["worn"]
        for name in [each for each in notes["files"] if each not in themes and each != worn]:  # FL needs the wallpaper of what it wears
            if self._fingerprint(folder, name) == notes["files"][name]:  # or else someone changed it, so it isn't ours any more
                for path in self._paths(folder, name).values():
                    remove(path)
            del notes["files"][name]
        self._save()

    def _download(self, wanted: str) -> bytes:
        try:
            data = self._fetch(wanted)
        except Exception as error:
            log.info("Can't download picture %s (%s)", wanted[:12], error)
            raise PictureMissing from error
        if sha256(data) != wanted:
            raise PictureMissing
        return data

    def _fingerprint(self, folder: Path, name: str) -> str:
        return sha256(b"".join(sha256(read(path)).encode() for path in self._paths(folder, name).values()))

    # Wearing

    def _dress_closed(self, folder: Path, picked: bool = False) -> None:
        """Writes what FL wears when it starts. picked: it was open and couldn't be operated before."""
        skin, notes = self._memory["skin"], self._notes(folder)
        current_path, notes_path = folder / CURRENT, folder.parent / NOTES
        if picked:
            unpicked, notes["unpicked"] = notes["unpicked"], None
            if self._colours(self._worn(folder)) != unpicked:
                self._save()
                return self._tell("failed", "pick")  # you picked another one in FL meanwhile
        self._keep_before(folder)
        try:
            if skin["name"]:
                theme = self._memory["themes"][skin["name"]]
                write(current_path, self._text(skin["name"], theme, current=True).encode("utf-8"))
                colours = notes_text(theme["values"])
                if colours:
                    notes_path.parent.mkdir(parents=True, exist_ok=True)
                    write(notes_path, colours.encode("utf-8"))
                self._fl.dress(self._settings(skin["name"], theme))
                notes.update(worn=skin["name"], by_hand=False)
            else:
                before = notes["before"]
                for path, text in ((current_path, before["current"]), (notes_path, before["notes"])):
                    write(path, text.encode("utf-8")) if text is not None else remove(path)
                self._fl.restore(before["settings"])
                notes.update(worn="", before=None)  # what you pick in FL from now on is what the next theme comes back to
        except OSError as error:
            log.warning("Can't dress FL in %s (%s)", folder, error)
            self._blocked = True
            return self._tell("failed", "folder")
        log.info("FL wears %s when it starts", skin["name"] or "the theme from before")
        self._followed(folder, closed=True)

    def _keep_before(self, folder: Path) -> None:
        """What FL wears now, for "Back to the theme from before", unless a theme from here came first."""
        notes = self._notes(folder)
        if notes["before"] is None:
            current, colours = read(folder / CURRENT), read(folder.parent / NOTES)
            notes["before"] = {"current": current.decode("utf-8", "replace") if current is not None else None,
                               "notes": colours.decode("utf-8", "replace") if colours is not None else None,
                               "settings": self._fl.remember(WALLPAPER)}
            self._save()

    def _settings(self, name: str, theme: dict) -> Dict[str, str]:
        """FL's own settings for the wallpaper, the way it writes them when you pick the theme."""
        values, picture = theme["values"], theme["picture"]
        back = values.get("BackColor")
        settings = {
            "BackMode": "0" if picture else "3",
            "BackPicFileName": f"%FLStudioUserData%\\Settings\\Themes\\{FOLDER}\\{name}.jpg" if picture else None,
            "BackColor": str(number_of("BackColor", back)) if isinstance(back, str) and COLOUR.fullmatch(back) and len(back) == 7 else None,
            "CustomBackColor": "1",
            "LastThemeFilename": f"{FOLDER}\\{name}.flstheme",
        }
        return {key: value for key, value in settings.items() if value is not None}

    @staticmethod
    def _colours(values: Dict[str, Any]) -> Dict[str, Any]:
        """What tells themes apart: everything but the wallpaper's file."""
        return {key: value for key, value in values.items() if key not in ("BackMode", "BackPicFilename", "BackHTMLFileName")}

    def _worn(self, folder: Path) -> Dict[str, Any]:
        return read_theme((read(folder / CURRENT) or b"").decode("utf-8", "replace"))

    def _wears(self, folder: Path, name: str) -> bool:
        """Whether FL wears this theme of ours. It fills in what the file doesn't have, and may round numbers."""
        worn = self._worn(folder)
        wanted = self._colours(read_theme(self._text(name, self._memory["themes"][name])))
        return bool(wanted) and all(key in worn and (worn[key] == value if isinstance(value, str) else abs(worn[key] - value) < 1e-3)
                                    for key, value in wanted.items())

    def _wear_open(self, window: int, folder: Path) -> None:
        skin, notes = self._memory["skin"], self._notes(folder)
        name = skin["name"]
        paths, current = self._paths(folder, name), folder / CURRENT
        self._keep_before(folder)  # before FL changes it
        self._tell("working")
        picture = read(paths["thumbnail"])
        try:
            for stale in paths["thumbnail"].parent.glob("thm*.png"):  # left behind by a loader that was stopped half way
                if read(stale) == marker():
                    remove(stale)
            write(paths["thumbnail"].with_suffix(".png"), marker())
            remove(paths["thumbnail"])
            time.sleep(0.8)  # FL's list notices new files by itself
            before = self._stamp(current)
            self._fl.pick(window, MARK, lambda: self._stamp(current) != before and self._wears(folder, name))
            log.info("FL wears %s", name)
            notes.update(worn=name, unpicked=None)
            self._followed(folder)
        except self._fl.Busy:
            self._tell("waiting", "busy")
        except (self._fl.Unable, OSError) as reason:
            self._failures += 1
            if isinstance(reason, OSError) and self._failures < TRIES:
                log.warning("FL didn't change its theme, try %s (%s)", self._failures, reason)
                return self._tell("waiting", "busy")
            log.warning("This theme has to be picked by hand: %s (%s)", name, reason)
            notes["unpicked"] = self._colours(self._worn(folder))
            self._followed(folder, by_hand=True)
        finally:
            try:
                if picture is not None:
                    write(paths["thumbnail"], picture)
                remove(paths["thumbnail"].with_suffix(".png"))
            except OSError:
                pass

    @staticmethod
    def _stamp(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _followed(self, folder: Path, by_hand: bool = False, closed: bool = False) -> None:
        self._notes(folder).update(revision=self._memory["skin"]["revision"], by_hand=by_hand)
        self._failures = 0
        self._save()
        self._tell(*(("failed", "pick") if by_hand else ("done", "closed" if closed else "")))
        self._wake.set()

    def _tell(self, step: str = "", why: str = "") -> None:
        skin = self._memory["skin"] or {"revision": None, "name": ""}
        before = self._folder and (self._notes(self._folder)["before"] or {}).get("settings") or {}
        last = next((value for value in before.values() if isinstance(value, dict) and value.get("LastThemeFilename")), {})
        report = {
            "fls": self._fl.installed() if self._folder else [], "themes": [],
            "revision": skin["revision"], "wearing": skin["name"] or "", "step": step, "why": why,
            "before": re.sub(r"(?i)\.flstheme$", "", re.split(r"[\\/]", last.get("LastThemeFilename") or "")[-1]),
        }
        if report != self.report:
            self.report = report
            self.on_change()

    # Memory

    def _remember(self) -> None:
        try:
            text = self._path.read_text(encoding="utf-8")
            found = json.loads(text)
            if set(found) == set(self._memory) and all(isinstance(found[each], dict) for each in ("themes", "folders")):
                self._memory, self._saved = found, text
                return
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as error:
            log.warning("Forgot the FL themes, because %s can't be read (%s)", self._path, error)
        self._saved = ""

    def _save(self) -> None:
        text = json.dumps(self._memory)
        if text == self._saved or not (self._memory["skin"] or self._saved):
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(self._path)
        self._saved = text
