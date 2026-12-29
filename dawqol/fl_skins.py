"""Themes for FL Studio: writes their files, and has FL wear the one chosen on dawqol.com.

Works like skins.py does for Live: every choice there has a revision, FL follows each one once, and what you pick in FL
afterwards stays. All versions of FL share one folder of themes, in FL's user data folder. Ours go into its "dawqol"
folder, each with its wallpaper and the small picture that FL shows in its list. A theme with an animated background also
gets a small web page there, with the GIF or the video, which FL Studio on Windows plays behind its windows (BackMode 1).
FL on a Mac shows the picture.

A closed FL is dressed where it looks when it starts: "__current.flstheme" in that folder, the note colours in
"Note color presets/Auto saved.ncp" and the wallpaper in FL's settings. An open FL picks the theme in its own settings
(backends/fl_windows.py), and when that doesn't work, it gets the theme when it's closed, unless you picked another one
by then. What FL wore before the first theme from here, open or closed, is kept for "Back to the theme from before",
which waits until FL is closed. That's looked at when a theme is chosen, before any file of it is in FL's folder, and once
more right before it goes on, as long as none of ours is on. After that it stays, unless you picked another theme in FL
since: FL's settings name its file then. Only a moved slider doesn't count. It's often nowhere else, so it's also in a
file beside our themes, for when this loader's memory is gone. What's from here is never taken for it: when it's sure that
FL wears one of ours, and nobody knows any more what was there, FL gets its own look back.

What the dashboard hears about it is in "report", like Live's, with "fls" instead of "lives". Its step is "waiting"
(why: "hidden", "busy", "picture" while the wallpaper or its animated background can't be downloaded, or "open" while going back has to wait for FL
to close), "working", "done" (why "closed" when FL shows it at its next start) or "failed" (why "pick" when FL can't
be operated and you have to pick the theme yourself, "folder" when its files can't be written, or "allow" when a Mac's
owner has to allow that first).

Knows nothing about Windows and Macs: backends/fl_windows.py finds and operates FL, and fl_macos.py finds it there.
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
import urllib.parse
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import SITE, data_dir, put_on_disk
from .skins import COLOUR, alike, is_name
from .system import not_allowed

log = logging.getLogger(__name__)

POLL_SECONDS, SOON = 2.0, 0.5
TRIES = 4  # for what should work, but didn't
ASK_AGAIN = 30.0, 300.0  # seconds until a picture that didn't come is asked for again: one of the chosen theme, after some tries, or of another one
HELD = 15  # looks to wait while another program has the loader's memory. After that nobody will ever read it
AGAIN = 30.0  # seconds until another try at what couldn't be written, because another program had it or a Mac's owner didn't allow it. macOS only asks once
FOLDER = "dawqol"  # ours, in FL's Themes folder
CURRENT = "__current.flstheme"  # what FL wears when it starts
NOTES = Path("Note color presets", "Auto saved.ncp")  # its note colours when it starts, relative to "Settings"
BEFORE = "before.json"  # what FL wore before the first theme from here, beside ours. FL only lists files with the ending of themes
OURS = re.compile(rf"(?:^|[\\/]Themes[\\/]){FOLDER}[\\/][^\\/]+$", re.IGNORECASE)  # where FL's settings point to when that's from here
MARK = (255, 0, 254)  # the colour of a theme's picture while it's being looked for in FL's list
AS_RGB = {"Selected", "TextColor"}  # every other colour is written the other way round
SLIDERS = {"Hue", "Saturation", "Lightness", "Contrast", "Text"}  # what people move in FL's settings to change the whole theme
# Every key in the order FL writes them. (Number), [text], the others colours.
KEYS = [key for key in (
    "(Hue) (Saturation) (Lightness) (Contrast) (Text) Selected Highlight Mute Option StepEven StepOdd (Lightmode) (OverrideClips) "
    "TextColor " + " ".join(f"Meter{at}" for at in range(6)) + " " + " ".join(f"WaveClr{at} (WaveSpc{at})" for at in range(6)) + " "
    + " ".join(f"NoteColor{at}" for at in range(16)) + " " + " ".join(f"{part}Gridback ({part}GridCustom) ({part}GridContrast)" for part in ("PR", "PL", "EE"))
    + " (BackMode) [BackPicFilename] [BackHTMLFileName] BackColor").split()]
NAMES = {key.strip("()[]"): key[0] for key in KEYS}
LINE = re.compile(r"^\s*([A-Za-z]+\d*)\s*=(.*)$")
WALLPAPER = ("BackMode", "BackPicFileName", "BackColor", "CustomBackColor", "LastThemeFilename")  # FL's own settings
MEDIA = ("gif", "mp4")  # an animated background's file, which FL on Windows plays through a web page beside the theme (wallpaper_page)
SHOWN = {"0": "BackPicFileName", "1": "BackHTMLFileName"}  # BackMode -> the setting with the file that FL shows behind its windows then
MOST_MOTION = 15 * 1024 * 1024  # bytes, like MOST_FILE in api/motion.py
PAGE = ('<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>dawqol</title><style>html,body{{margin:0;width:100%;height:100%;overflow:hidden;'
        'background:{colour}}}img,video{{position:fixed;left:0;top:0;width:100%;height:100%;object-fit:cover}}</style></head><body>{shown}</body></html>\n')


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


def theme_text(values: Dict[str, Any], picture: str = "", page: str = "") -> str:
    """The whole file, laid out like FL's own: UTF-8 with a BOM and Windows line ends. What isn't there is left out,
    and a picture is a file name next to the theme or a path from FL's Themes folder, and so is a web page."""
    lines = []
    for key, kind in NAMES.items():
        value = picture if key == "BackPicFilename" else page if key == "BackHTMLFileName" else values.get(key)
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


def wallpaper_page(name: str, kind: str, colour: Optional[str] = None) -> str:
    """The web page that FL Studio on Windows shows behind its windows (BackMode 1), and which plays a theme's animated background. It lies beside
    the theme, and so do the GIF or the video and the picture, which shows until the video plays. site/skins/fl/motion.js makes the same one for ZIPs."""
    file, still = (urllib.parse.quote(f"{name}.{ending}", safe="") for ending in (kind, "jpg"))
    shown = f'<img src="{file}" alt="">' if kind == "gif" else f'<video src="{file}" poster="{still}" autoplay muted loop playsinline></video>'
    return PAGE.format(colour=colour if isinstance(colour, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", colour) else "#000000", shown=shown)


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


def palette(text: Optional[str]) -> List[tuple]:
    """The colours in that list. FL writes FF in front of them, and we 00."""
    return re.findall(r"(COLOR\d+)=..([0-9A-F]{6})", (text or "").upper())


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


def read_theirs(path: Path) -> Optional[str]:
    """None only when it isn't there. Raises OSError when nobody lets us look, or not right now. What isn't UTF-8 stays as it is, for writing it back."""
    try:
        return path.read_bytes().decode("utf-8", "surrogateescape")
    except (FileNotFoundError, NotADirectoryError):  # a Mac says that when a folder on the way is a file
        return None


def is_look(found: Any) -> bool:
    """Whether that's all of what FL looked like, the way FlSkins keeps it."""
    def text(value: Any) -> bool:
        return value is None or isinstance(value, str)
    return (isinstance(found, dict) and {"current", "notes", "settings"} <= set(found) and all(text(found.get(key)) for key in ("current", "notes", "name"))
            and isinstance(found["settings"], dict) and all(isinstance(values, dict) and all(map(text, values.values())) for values in found["settings"].values()))


def names_in(look: dict) -> List[str]:
    """The theme files that FL's settings name. Each version of FL names the one that was picked in it last, so FL wears one of them at most."""
    return [values["LastThemeFilename"] for values in look["settings"].values() if values.get("LastThemeFilename")]


def name_of(look: dict) -> str:
    """The theme's file. When the versions of FL name different ones, nobody can tell which it was, unless that's kept with the look."""
    names = {values["LastThemeFilename"] for values in look["settings"].values() if values.get("LastThemeFilename") is not None}  # "" is FL's own look
    return look["name"] or "" if "name" in look else names.pop() if len(names) == 1 else ""


def their_wallpaper(values: dict) -> bool:
    """Whether a version of FL shows a wallpaper of theirs: a picture (BackMode 0) or a web page (1). With another BackMode it's only left over from before."""
    shown = values.get(SHOWN.get(values.get("BackMode"), ""))
    return bool(shown) and not OURS.search(shown)


def write(path: Path, data: bytes) -> None:
    """All at once, so that FL never sees half a file."""
    temporary = path.with_name("dawqol.tmp")
    temporary.write_bytes(data)
    put_on_disk(temporary)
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


def hash_of(path: Path) -> str:
    """Of what's in a file of theirs, or of nothing when it isn't there. Raises OSError when nobody lets us look, or not right now, so that's tried again:
    a hash that fits no file would make one of ours that was cut off half way look like a look of theirs."""
    return sha256((read_theirs(path) or "").encode("utf-8", "surrogateescape"))


def list_of(path: Path) -> str:
    """The hash of the note colours in a list of FL's, whether FL or we wrote it. Raises OSError like hash_of."""
    return sha256(repr(palette(read_theirs(path))).encode())


def download(token: str, wanted: str) -> bytes:
    """A picture of one of your themes from dawqol.com, by its hash, or an animated background by "motion/" and its hash."""
    import urllib.request

    from .login import USER_AGENT, tls

    what, _, found = wanted.rpartition("/")
    if what not in ("", "motion"):
        raise ValueError(f"nothing like that to download: {what}")
    request = urllib.request.Request(f"{SITE}/connect/{what or 'picture'}/{found}", headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30, context=tls()) as reply:
        return reply.read(MOST_MOTION if what else 8 * 1024 * 1024)


class PictureMissing(Exception):
    """A wallpaper or the picture for FL's list can't be downloaded right now."""


# ---------- FL's wardrobe ----------

class FlSkins:
    def __init__(self, fl, fetch: Callable[[str], bytes], path: Optional[Path] = None):
        """fl: what finds and operates FL (backends/fl_windows.py or fl_macos.py). fetch: a picture's bytes from its hash."""
        self.on_change: Callable[[], None] = lambda: None
        self._fl = fl
        self._fetch = fetch
        self._path = path or data_dir() / "fl_skins.json"
        # skin: {"revision", "name", "keep"}. themes: name -> {"values", "picture", "thumbnail", and "motion": {"hash", "kind"} for an animated background}
        #   of everything that's in FL because of us.
        # folders: Themes folder -> {"revision": the last one it followed, "by_hand", "worn": the last one of ours FL put on,
        #   "before": {"current", "notes", "settings", "name": its file, for the page} from before the first one of ours, "files": name -> fingerprint,
        #   "seen": what FL wore when that was looked at, "lists": which note colours the last ones of ours brought along,
        #   "begun": while one of ours goes on into a closed FL, until that's done, the hashes of the look it wore then, of its note colours then and of ours:
        #   a loader that was ended half way, or that couldn't write all of it, leaves a mix of ours and theirs, and that's no new look of theirs,
        #   "unpicked": the colours FL wore when it couldn't be operated: it gets the theme once it's closed, if it still wears those,
        #   "alone": whether an open FL put it on, so that the other versions still have their own wallpapers}
        self._memory: Dict[str, Any] = {"skin": None, "themes": {}, "folders": {}}
        self._held = HELD
        self._remembers = self._remember()
        self._beside: set = set()  # Themes folders whose look from before was written down beside our themes, since this loader started
        self._seen: Optional[tuple] = None  # the folder and the choice that it was looked at for, before our files changed there
        self._offered: Optional[dict] = None
        self._resting = True
        self._folder: Optional[Path] = None
        self._blocked = ""  # why its files can't be written
        self._trouble = ""  # and what was logged about it
        self._looked = 0.0
        self._failures = 0
        self._missing: Dict[str, tuple] = {}  # hash of a picture that didn't come -> how often it was asked for, and when
        self._hashes: Dict[Path, tuple] = {}  # file of ours -> its time and size, and its hash then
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
        """What to wear: {"revision", "name", "values", "picture", "thumbnail", "keep"}, and "motion" for an animated background. No name means the theme from before."""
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
        self._remembers = self._remembers or self._remember()
        if not self._remembers:
            return
        offered, self._offered = self._offered, None
        news = offered is not None and self._accept(offered)
        folder = self._fl.themes_folder() if self._fl.installed() and (self._memory["skin"] or not self._fl.ASKS) else None
        if folder != self._folder or news or self._blocked and time.monotonic() - self._looked > AGAIN:
            self._folder, self._blocked, self._looked = folder, "", time.monotonic()
        skin = self._memory["skin"]
        if not folder or self._blocked:
            return self._tell("failed", self._blocked) if folder and skin else self._tell()
        if skin and self._notes(folder)["revision"] != skin["revision"] and self._seen != (folder, skin["revision"]):
            if not self._keep_before(folder, goes_on=bool(skin["name"]) or not self._notes(folder)["worn"]):  # what's only just coming can't be what FL wears
                return
            self._seen = folder, skin["revision"]
        try:
            self._update_files(folder)
        except PictureMissing:
            return self._tell("waiting", "picture") if skin else self._tell()
        except OSError as error:
            self._stuck(folder, error)
            return self._tell("failed", self._blocked) if skin else self._tell()
        if not skin:
            return self._tell()
        notes, windows = self._notes(folder), self._fl.running()
        if notes["revision"] == skin["revision"]:
            # An FL that couldn't be operated and still wears the colours it wore then hasn't been picked by hand, unless it also shows the theme's kind of
            # wallpaper: then it has all of it. If not, it gets the theme when it's closed, like the animated background that an older loader left out
            if skin["name"] and (notes["by_hand"] or not notes["worn"]) and self._wears(folder, skin["name"], notes["unpicked"]):
                self._put_on(notes, by_hand=False, alone=True)  # you picked it yourself. An older loader didn't write down that it's on
                self._save()
            if skin["name"] and (folder not in self._beside or notes["by_hand"]) and not self._keep_before(folder, goes_on=notes["by_hand"]):
                return  # an older loader put it on, or it still has to be picked, and until then you can pick another one
            if notes["unpicked"] is not None and not windows:
                return self._dress_closed(folder, picked=True)
            if notes["by_hand"]:  # "other": you picked another one in FL, so it doesn't get this one any more
                return self._tell("failed", "pick" if notes["unpicked"] is not None else "other")
            if notes.get("alone") and not windows:
                self._dress_others(folder)
            return self._tell("done", "" if windows else "closed")
        if not windows:
            return self._dress_closed(folder)
        if not skin["name"]:
            if not self._keep_before(folder, goes_on=not notes["worn"]):
                return
            if notes["worn"] or any(notes["before"][key] != value for key, value in self._look(folder).items()):
                return self._tell("waiting", "open")
            if (folder / FOLDER / BEFORE).exists():  # so a computer that shares the folder, or a loader without its memory, doesn't bring that back later
                self._write_down(folder, {**notes["before"], "back": skin["revision"]})
            notes.update(before=None, begun=None, lists=[])  # none of ours came on
            return self._followed(folder)
        why = self._fl.busy(windows[0])
        if why:
            return self._tell("waiting", why)
        self._wear_open(windows[0], folder)

    def _accept(self, offered: dict) -> bool:
        """Remember a new choice. Says whether it changes anything."""
        revision, name, values = offered.get("revision"), offered.get("name"), offered.get("values")
        pictures = [offered.get(key) for key in ("picture", "thumbnail")]
        keep = [each for each in offered.get("keep") or [] if is_name(each)]
        motion = offered.get("motion")  # one that makes no sense is left out, and FL shows the picture
        motion = ({"hash": motion["hash"], "kind": motion["kind"]} if isinstance(motion, dict) and isinstance(motion.get("hash"), str)
                  and re.fullmatch(r"[0-9a-f]{64}", motion["hash"]) and motion.get("kind") in MEDIA else None)
        if (type(revision) is not int or not (name is None or is_name(name)) or not isinstance(values, dict)
                or not all(each is None or (isinstance(each, str) and re.fullmatch(r"[0-9a-f]{64}", each)) for each in pictures)):
            log.warning("Ignoring an FL theme that makes no sense")
            return False
        memory, skin = self._memory, {"revision": revision, "name": name, "keep": keep}
        kept = memory["themes"].get(name) if name is not None and memory["skin"] and memory["skin"]["revision"] == revision else None
        if kept and motion and "motion" not in kept and self._moves():  # a loader before s1.1 kept it without its animated background
            kept["motion"] = motion  # only ever added: dawqol.com's public version leaves it out
            for path, notes in memory["folders"].items():  # FL gets it where that loader put the theme on, like a new revision of it, unless you picked another one since
                if notes["revision"] == revision and notes["worn"] == name and not notes["by_hand"] and self._wears(Path(path), name):
                    notes["revision"] = None
        elif skin == memory["skin"]:
            return False
        if name is not None and (not memory["skin"] or memory["skin"]["revision"] != revision):
            memory["themes"][name] = {"values": values, "picture": pictures[0], "thumbnail": pictures[1], **({"motion": motion} if motion else {})}
        memory["skin"], self._failures, self._missing = skin, 0, {}
        memory["themes"] = {each: theme for each, theme in memory["themes"].items() if each in keep or each == name}
        self._save()
        return True

    def _notes(self, folder: Path) -> dict:
        return self._memory["folders"].setdefault(os.path.normcase(folder), {
            "revision": None, "by_hand": False, "worn": "", "before": None, "files": {}, "unpicked": None})

    # Files

    def _paths(self, folder: Path, name: str) -> Dict[str, Path]:
        ours = folder / FOLDER
        return {"theme": ours / f"{name}.flstheme", "picture": ours / f"{name}.jpg", "thumbnail": ours / f"thm{name}.jpg",
                "page": ours / f"{name}.html", **{kind: ours / f"{name}.{kind}" for kind in MEDIA}}

    def _text(self, name: str, theme: dict, current: bool = False) -> str:
        """The theme's file. In FL's own __current.flstheme, its wallpaper and its web page are paths from the Themes folder."""
        def beside(ending: str) -> str:
            return os.path.join(FOLDER, f"{name}.{ending}") if current else f"{name}.{ending}"
        picture = theme["picture"] and beside("jpg")
        page = beside("html") if self._moving(theme) else ""
        values = {**theme["values"], "BackMode": 1 if page else 0 if picture else 3}
        return theme_text(values, picture or "", page)

    def _moves(self) -> bool:
        """Whether this FL plays a web page behind its windows, and with it an animated background: backends/fl_windows.py says so."""
        return getattr(self._fl, "HTML_WALLPAPER", False) is True

    def _moving(self, theme: dict) -> Optional[dict]:
        """The animated background that FL plays for this theme, or None: then it shows the picture."""
        return theme.get("motion") if self._moves() and theme.get("picture") else None

    def _wanted(self, theme: dict) -> Dict[str, Optional[str]]:
        """The files beside a theme that come from dawqol.com: kind -> the hash of what has to be in it, or None when there's none."""
        motion = self._moving(theme)
        return {"picture": theme["picture"], "thumbnail": theme["thumbnail"], **{kind: motion["hash"] if motion and motion["kind"] == kind else None for kind in MEDIA}}

    def _update_files(self, folder: Path) -> None:
        """Puts every theme of ours into FL's folder, with its pictures, and takes away the ones deleted on dawqol.com. Raises PictureMissing when the
        chosen one isn't whole. dawqol.com only has the finished pictures of what's worn, so an older one's may be gone for good."""
        notes, themes, waits = self._notes(folder), self._memory["themes"], False
        chosen = self._memory["skin"] and self._memory["skin"]["name"]
        known, kept = ({alike(name) for name in names} for names in (notes["files"], themes))  # Windows and Macs don't tell "kit" from "Kit"
        if themes:
            (folder / FOLDER).mkdir(parents=True, exist_ok=True)
        for name, theme in sorted(themes.items(), key=lambda each: each[0] != chosen):
            paths, text, changed = self._paths(folder, name), self._text(name, theme).encode("utf-8"), False
            if self._hash(paths["theme"]) != sha256(text) or name not in notes["files"] and alike(name) in known:  # then the file gets the new name, too
                write(paths["theme"], text)
            for kind, wanted in self._wanted(theme).items():
                if wanted and self._hash(paths[kind]) != wanted:
                    try:
                        write(paths[kind], self._download(wanted, name == chosen, "motion" if kind in MEDIA else ""))
                    except PictureMissing:
                        waits = waits or name == chosen
                        changed = changed or paths[kind].exists()  # it's somebody's own now
                elif not wanted:
                    remove(paths[kind])
            moving = self._moving(theme)
            page = moving and wallpaper_page(name, moving["kind"], theme["values"].get("BackColor")).encode("utf-8")
            if page and self._hash(paths["page"]) != sha256(page):
                write(paths["page"], page)
            elif not page:
                remove(paths["page"])
            if not changed:
                notes["files"][name] = self._fingerprint(folder, name, self._hash)
        worn = notes["worn"]
        for name in [each for each in notes["files"] if each not in themes and each != worn]:  # FL needs the wallpaper of what it wears
            if alike(name) not in kept and self._fingerprint(folder, name) == notes["files"][name]:  # or else someone changed it, so it isn't ours any more
                for path in self._paths(folder, name).values():
                    remove(path)
            del notes["files"][name]
        self._save()
        if waits:
            raise PictureMissing

    def _download(self, wanted: str, chosen: bool, what: str = "") -> bytes:
        tries, asked = self._missing.get(wanted, (0, 0.0))
        if tries >= (TRIES if chosen else 1) and time.monotonic() - asked < ASK_AGAIN[not chosen]:
            raise PictureMissing
        self._missing[wanted] = tries + 1, time.monotonic()
        try:
            data = self._fetch(f"{what}/{wanted}" if what else wanted)
        except Exception as error:
            log.info("Can't download %s %s (%s)", what or "picture", wanted[:12], error)
            raise PictureMissing from error
        if sha256(data) != wanted:
            raise PictureMissing
        del self._missing[wanted]
        return data

    def _hash(self, path: Path) -> str:
        """That of a file of ours. This is asked with every look, and the wallpapers are big, so it's only read when its time or its size is another."""
        try:
            now = path.stat()
        except OSError:
            return ""
        if self._hashes.get(path, ())[:2] != (now.st_mtime_ns, now.st_size):
            data = read(path)
            if data is None:
                return ""
            self._hashes[path] = now.st_mtime_ns, now.st_size, sha256(data)
        return self._hashes[path][2]

    def _fingerprint(self, folder: Path, name: str, hash_of: Callable[[Path], str] = lambda path: sha256(read(path))) -> str:
        return sha256(b"".join(hash_of(path).encode() for path in self._paths(folder, name).values()))

    def _stuck(self, folder: Path, error: OSError) -> None:
        if str(error) != self._trouble:  # it's tried again and again
            log.warning("Can't write into %s (%s)", folder, error)
        self._trouble, self._blocked = str(error), "allow" if not_allowed(error) else "folder"

    # Wearing

    def _dress_closed(self, folder: Path, picked: bool = False) -> None:
        """Writes what FL wears when it starts. picked: it was open and couldn't be operated before."""
        skin, notes = self._memory["skin"], self._notes(folder)
        current_path, notes_path = folder / CURRENT, folder.parent / NOTES
        if picked and self._colours(read_theme(read_theirs(current_path) or "")) != notes["unpicked"]:
            notes["unpicked"] = None
            self._save()
            return self._tell("failed", "other")  # you picked another one in FL meanwhile
        if not self._keep_before(folder, goes_on=bool(skin["name"]) or not notes["worn"]):  # when none of ours came on, "Back" changes nothing
            return
        try:
            if skin["name"]:
                theme = self._memory["themes"][skin["name"]]
                colours = notes_text(theme["values"])
                notes["begun"] = notes.get("begun") or [hash_of(current_path), list_of(notes_path), sha256(repr(palette(colours)).encode())]
                self._save()
                if colours:
                    notes_path.parent.mkdir(parents=True, exist_ok=True)
                    write(notes_path, colours.encode("utf-8"))
                self._fl.dress(self._settings(skin["name"], theme, folder))
                write(current_path, self._text(skin["name"], theme, current=True).encode("utf-8"))  # last, so FL wears "unpicked" until all of it worked
                self._put_on(notes, by_hand=False)
            else:
                before, known = notes["before"], self._written_down(folder) or {}
                if known.get("back") != skin["revision"]:  # or else it went back already, with the loader from before this one or on another computer
                    for path, text in ((current_path, before["current"]), (notes_path, before["notes"])):
                        if text is None:
                            remove(path)
                            continue
                        path.parent.mkdir(parents=True, exist_ok=True)  # FL's folder can be a new one
                        write(path, text.encode("utf-8", "surrogateescape"))
                self._fl.restore(before["settings"])
                notes.update(worn="", before=None, begun=None, lists=[])  # what you pick in FL from now on is what the next theme comes back to
                if (folder / FOLDER / BEFORE).exists():
                    self._write_down(folder, {**before, "back": skin["revision"]})
        except OSError as error:
            self._stuck(folder, error)
            return self._tell("failed", self._blocked)
        log.info("FL wears %s when it starts", skin["name"] or "the theme from before")
        notes["alone"] = False
        self._followed(folder, closed=True)

    def _dress_others(self, folder: Path) -> None:
        """All versions of FL wear the same theme, but each has its own settings for the wallpaper, and an open one only writes its own."""
        name, notes = self._memory["skin"]["name"], self._notes(folder)
        notes["alone"] = False
        if name and self._wears(folder, name) and self._keep_before(folder):  # or else you picked another one since
            settings = self._settings(name, self._memory["themes"][name], folder)
            others = [path for path, values in self._fl.remember(WALLPAPER).items()
                      if (values["LastThemeFilename"] or "").lower() != settings["LastThemeFilename"].lower()]
            try:
                self._fl.restore(dict.fromkeys(others, settings))
            except OSError as error:
                log.warning("Can't dress the other versions of FL (%s)", error)
        self._save()

    def _put_on(self, notes: dict, **more: Any) -> None:
        """FL wears the chosen theme now."""
        name, lists = self._memory["skin"]["name"], notes.get("lists", [])
        colours = palette(notes_text(self._memory["themes"][name]["values"]))
        if colours:  # or else FL keeps the ones it had
            lists = [*lists, sha256(repr(colours).encode())][-9:]
        notes.update(more, worn=name, unpicked=None, seen=None, begun=None, lists=lists)

    def _keep_before(self, folder: Path, goes_on: bool = False) -> bool:
        """What FL wore before the first theme from here, for "Back to the theme from before". goes_on: the next one from here is about to go on, so what FL
        wears now is what it comes back to, when that's theirs: as none of ours is on, or as you picked another theme in FL since."""
        notes = self._notes(folder)
        before, worn, seen, begun = notes["before"], notes["worn"], notes.get("seen"), notes.get("begun")
        try:
            nobody_knows = before is None
            if before and "name" not in before:  # an older loader kept it, and that may be ours
                kept, before = before, self._theirs(folder, before, self._written_down(folder))
                nobody_knows = kept["current"] is not None and before["current"] is None
            if goes_on and not nobody_knows and self._unchanged(folder, begun):
                pass  # one of ours was cut off half way, and nobody picked anything in FL since
            elif nobody_knows or goes_on:
                begun = None  # what was cut off half way is over: FL wears something else by now
                look = self._look(folder)
                was, seen = seen, [sha256(json.dumps(each).encode()) for each in ([look["current"], *names_in(look)], look)]
                if before and was and seen[0] == was[0]:  # so it was looked at already, and since then our folder may have got a theme that's much like it
                    if seen != was and not worn and before["current"] == look["current"]:
                        before = self._theirs(folder, {**look, "name": before["name"]}, before)  # FL writes its note colours when it closes
                elif nobody_knows or not worn:
                    before = self._theirs(folder, look, before or self._written_down(folder))
                    worn = "" if worn and self._from_here(folder, look) is False else worn  # none of ours is on, so what they change from now on is theirs too
                else:
                    picked = self._picked_since(folder, look, before)
                    before, worn = (picked, "") if picked else (before, worn)
        except OSError as error:
            if not not_allowed(error):
                raise  # someone else has it right now, so the next look in two seconds may work
            self._blocked = "allow"
            self._tell("failed", "allow")
            return False
        if (before, worn, seen, begun) != (notes["before"], notes["worn"], notes.get("seen"), notes.get("begun")):
            notes.update(before=before, worn=worn, seen=seen, begun=begun)
            self._save()
        new = {path: values for path, values in self._fl.remember(self._names()).items() if path not in notes["before"]["settings"]}
        if new:  # a version of FL that was installed since then
            notes["before"]["settings"].update(self._theirs(folder, {"current": None, "notes": None, "settings": new}, None)["settings"])
            self._save()
        if self._moves():
            self._fill_html(folder)
        if self._memory["skin"]["name"]:
            self._beside.add(folder)
            self._write_down(folder, notes["before"])
        return True

    @staticmethod
    def _unchanged(folder: Path, begun: Any) -> bool:
        """Whether FL still wears what it wore when one of ours began to go on, with the note colours it had then or ours: nobody picked anything since."""
        return isinstance(begun, list) and len(begun) > 1 and begun[0] == hash_of(folder / CURRENT) and list_of(folder.parent / NOTES) in begun[1:]

    @staticmethod
    def _write_down(folder: Path, look: dict) -> None:
        beside, data = folder / FOLDER / BEFORE, json.dumps(look).encode("utf-8")
        try:
            if read(beside) != data and beside.parent.is_dir():  # or else it's written with the next look, once our folder is there
                write(beside, data)
        except OSError as error:
            log.warning("Can't write %s (%s)", beside, error)  # the loader's memory has it too

    def _picked_since(self, folder: Path, look: dict, before: dict) -> Optional[dict]:
        """What FL wears now, when that's a theme that somebody picked in it since then, and none of ours: its settings name another file than before. Or FL
        wears that file again, with something that's not in the file."""
        picked, again, others, wallpaper = {}, {}, {}, False
        for path, values in look["settings"].items():
            name, its = values["LastThemeFilename"] or "", before["settings"].get(path, {})
            if OURS.search(name) or not name:
                others[path] = its if name else values
            elif name != its.get("LastThemeFilename"):
                picked[path] = values
            else:
                again[path] = values if their_wallpaper(values) else its  # picking it again takes the wallpaper away
                wallpaper = wallpaper or their_wallpaper(values)
        its_own = {**look, "settings": {**others, **again, **picked}}
        if picked:
            ours, file = self._from_here(folder, its_own), self._its_file(folder, its_own)
            if ours or ours is None and not file:
                return None
        else:
            file = self._its_file(folder, {**look, "settings": again})
            if not file or self._from_here(folder, look) is not False or not wallpaper and self._fits(look, [self._file(folder, file)]) == 2:
                return None
        return self._theirs(folder, {**its_own, "name": file or name_of({"settings": picked})}, before)

    def _look(self, folder: Path) -> dict:
        """What FL wears when it starts. Raises OSError like read_theirs."""
        return {"current": read_theirs(folder / CURRENT), "notes": read_theirs(folder.parent / NOTES), "settings": self._fl.remember(self._names())}

    def _names(self) -> tuple:
        """FL's own settings that a look keeps: with the web page, where FL shows one."""
        return WALLPAPER + ("BackHTMLFileName",) if self._moves() else WALLPAPER

    def _fill_html(self, folder: Path) -> None:
        """A look from before that an older loader kept has no web page in it. It gets the one that FL's settings name now, unless that's ours."""
        settings = self._notes(folder)["before"]["settings"]
        missing = [path for path, values in settings.items() if "BackHTMLFileName" not in values]
        if missing:
            now = self._fl.remember(("BackHTMLFileName",))
            for path in missing:
                page = (now.get(path) or {}).get("BackHTMLFileName")
                settings[path]["BackHTMLFileName"] = None if OURS.search(page or "") else page
            self._save()

    def _written_down(self, folder: Path) -> Optional[dict]:
        """The look from before the first theme from here, out of the file beside our themes: that stays when somebody uninstalls the loader, and moves
        along with FL's folder. Or what's known from the folder that FL had until then."""
        try:
            beside = json.loads(read_theirs(folder / FOLDER / BEFORE) or "null")
        except ValueError:
            beside = None  # damaged
        others = [notes["before"] for path, notes in reversed(self._memory["folders"].items()) if path != os.path.normcase(folder)]
        return next((look for look in (beside, *others) if is_look(look) and ("name" in look or not self._from_here(folder, look))), None)  # with a name, somebody looked

    def _from_here(self, folder: Path, look: dict) -> Optional[bool]:
        """Whether that's a theme out of our folder, also when somebody moved its sliders since. None when nobody can tell: one of ours may have been made from
        a look of theirs. FL's settings say it when all of its versions name one of ours, and our wallpaper does. A single version can still name what was
        picked in it long ago, or on another computer, so then it's the file that fits best."""
        theirs, ours = ([name for name in names_in(look) if bool(OURS.search(name)) is here] for here in (False, True))
        picture, page = (re.search(rf"^{key}=(.*)$", look["current"] or "", re.M) for key in ("BackPicFilename", "BackHTMLFileName"))
        mode = read_theme(look["current"] or "").get("BackMode")
        if ours and len(ours) == len(look["settings"]) or any(found and OURS.search(found.group(1).strip()) and mode == shown for found, shown in ((picture, 0), (page, 1))):
            return True  # with another BackMode the picture or the page is only left over
        fits, its = self._fits(look, self._there(folder)), self._fits(look, [self._file(folder, name) for name in theirs])
        if ours and fits > its:
            return True
        return None if fits > its or ours and fits and fits == its else False

    @staticmethod
    def _file(folder: Path, name: str) -> Dict[str, Any]:
        return read_theme((read(folder / name) or b"").decode("utf-8", "replace"))

    def _its_file(self, folder: Path, look: dict) -> str:
        """The file of theirs that FL wears, when its settings name it. They may have moved its sliders."""
        names = [name for name in names_in(look) if not OURS.search(name)]
        return next((name for fits in (2, 1) for name in names if self._fits(look, [self._file(folder, name)]) == fits), "")

    @classmethod
    def _fits(cls, look: dict, themes: List[Dict[str, Any]]) -> int:
        """2 when that's how FL wears one of these themes, 1 when it's one apart from FL's sliders."""
        worn = read_theme(look["current"] or "")
        return max((2 if cls._like(worn, theme) else int(cls._like(worn, {key: value for key, value in theme.items() if key not in SLIDERS})) for theme in themes), default=0)

    @staticmethod
    def _there(folder: Path) -> List[Dict[str, Any]]:
        """The themes in our folder, also those that this loader knows nothing about."""
        return [read_theme(data.decode("utf-8", "replace")) for data in map(read, sorted((folder / FOLDER).glob("*.flstheme"))) if data]

    def _theirs(self, folder: Path, look: dict, known: Optional[dict]) -> dict:
        """That look without anything from here. In its place comes what's known from before that, or nothing, which is FL's own. When nobody can tell whether
        it's from here, it's what's known as well, unless FL went back to that already, or this loader knows that none of ours came on. Or else it's theirs.
        FL's own is in its list anyway, so when only the file beside our themes knows another one, that's worth more. A look with a name was looked at before."""
        ours, chosen, first = "name" not in look and self._from_here(folder, look), self._memory["skin"]["name"], self._notes(folder)["before"] is None
        fls_own, settings = look["current"] is None and not any(map(their_wallpaper, look["settings"].values())), {}
        if ours is None:  # unless it's what "Back" brought: then it's like one of ours
            ours = bool(known and (chosen or first) and ("back" not in known or not self._fits(known, self._there(folder))))
        elif fls_own and "name" not in look and first and known and known["current"]:
            ours = bool("back" not in known and chosen)
        for path, values in look["settings"].items():
            its = known["settings"].get(path) if known else None
            if OURS.search(values.get("LastThemeFilename") or "") or ours and its and (self._half(values, its) or fls_own and not values.get("LastThemeFilename")):
                values = its or {}  # FL's own settings with a look that isn't FL's own would be a mix that nobody had
            else:
                for key, mode in (("BackPicFileName", "0"), ("BackHTMLFileName", "1")):  # ours, left in a look of theirs
                    if OURS.search(values.get(key) or ""):
                        values = {**values, key: None, "BackMode": None if values.get("BackMode") == mode else values.get("BackMode")}
            settings[path] = {name: values.get(name) for name in WALLPAPER + (("BackHTMLFileName",) if "BackHTMLFileName" in values else ())}
        if ours and known:
            return {"current": known["current"], "notes": known["notes"], "settings": settings, "name": name_of(known)}
        notes, colours = look["notes"], palette(look["notes"])  # those can be ours on their own, when somebody picked another theme since
        its_own = None if ours else notes_text(read_theme(look["current"] or ""))  # an open FL only writes the list when it closes
        if colours and colours != palette(its_own) and (sha256(repr(colours).encode()) in self._notes(folder).get("lists", [])
                                                        or colours in (palette(notes_text(theme)) for theme in self._there(folder))):
            notes = its_own or (known or {}).get("notes")
        name = look["name"] if "name" in look else self._its_file(folder, look) or name_of({"settings": settings})
        return {"current": None if ours else look["current"], "notes": notes, "settings": settings, "name": name}

    @staticmethod
    def _half(values: dict, its: dict) -> bool:
        """Whether a version of FL got only the first of our settings, from an older loader that was ended right then, after the look: those wrote the theme's
        name last. its: what it had before. Another wallpaper of theirs, or a mode that's none of ours, is somebody's own."""
        if values.get("LastThemeFilename") != its.get("LastThemeFilename") or values == its:
            return False
        shown = SHOWN.get(values.get("BackMode"), "")
        if their_wallpaper(values) and values.get(shown) != its.get(shown):
            return False  # one that was only left over is still the same
        return (bool(OURS.search(values.get("BackPicFileName") or "")) or values.get("BackMode") == "1" and bool(OURS.search(values.get("BackHTMLFileName") or ""))
                or values.get("BackMode") in ("0", "1", "3") and values.get("BackMode") != its.get("BackMode"))

    def _settings(self, name: str, theme: dict, folder: Path) -> Dict[str, str]:
        """FL's own settings for the wallpaper, the way it writes them when you pick the theme. A closed FL starts with a web page
        from its whole path (work-in-progress/s1.1/fl-test/results.md), so that's how ours is in there."""
        values, picture, moving = theme["values"], theme["picture"], self._moving(theme)
        back = values.get("BackColor")
        settings = {
            "BackMode": "1" if moving else "0" if picture else "3",
            "BackPicFileName": os.path.join("%FLStudioUserData%", "Settings", "Themes", FOLDER, f"{name}.jpg") if picture else None,
            "BackHTMLFileName": str(folder / FOLDER / f"{name}.html") if moving else None,
            "BackColor": str(number_of("BackColor", back)) if isinstance(back, str) and COLOUR.fullmatch(back) and len(back) == 7 else None,
            "CustomBackColor": "1",
            "LastThemeFilename": os.path.join(FOLDER, f"{name}.flstheme"),
        }
        return {key: value for key, value in settings.items() if value is not None}

    @staticmethod
    def _colours(values: Dict[str, Any]) -> Dict[str, Any]:
        """What tells themes apart: everything but the wallpaper's file."""
        return {key: value for key, value in values.items() if key not in ("BackMode", "BackPicFilename", "BackHTMLFileName")}

    def _worn(self, folder: Path) -> Dict[str, Any]:
        return read_theme((read(folder / CURRENT) or b"").decode("utf-8", "replace"))

    def _wears(self, folder: Path, name: str, unpicked: Optional[Dict[str, Any]] = None) -> bool:
        """Whether FL wears this theme of ours. unpicked: the colours it wore when it couldn't be operated. While it still wears those, it also has to show
        the theme's kind of wallpaper: a picture, a web page or none."""
        worn, theme = self._worn(folder), read_theme(self._text(name, self._memory["themes"][name]))
        return self._like(worn, theme) and (self._colours(worn) != unpicked or worn.get("BackMode") == theme["BackMode"])

    @classmethod
    def _like(cls, worn: Dict[str, Any], theme: Dict[str, Any]) -> bool:
        """Whether that's how FL wears this theme. It fills in what the file doesn't have, and may round numbers."""
        wanted = cls._colours(theme)
        return bool(wanted) and all(key in worn and (worn[key] == value if isinstance(value, str) else abs(worn[key] - value) < 1e-3)
                                    for key, value in wanted.items())

    def _wear_open(self, window: int, folder: Path) -> None:
        skin, notes = self._memory["skin"], self._notes(folder)
        name = skin["name"]
        paths, current = self._paths(folder, name), folder / CURRENT
        if not self._keep_before(folder, goes_on=not self._failures):  # before FL changes it, which may have worked the last time
            return
        if not self._fl.CAN_PICK:
            notes["unpicked"] = self._colours(self._worn(folder))
            return self._followed(folder, by_hand=True)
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
            self._put_on(notes, alone=True)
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
        notes = self._notes(folder)
        notes.update(revision=self._memory["skin"]["revision"], by_hand=by_hand, unpicked=notes["unpicked"] if by_hand else None)
        self._failures, self._trouble = 0, ""
        self._save()
        self._tell(*(("failed", "pick") if by_hand else ("done", "closed" if closed else "")))
        self._wake.set()

    def _tell(self, step: str = "", why: str = "") -> None:
        skin = self._memory["skin"] or {"revision": None, "name": ""}
        look = self._folder and self._notes(self._folder)["before"] or {}
        before = [values for values in look.get("settings", {}).values() if isinstance(values, dict)]
        last = name_of(look) if look else ""
        if look and look["current"] is None:  # without that file it's FL's own look, whatever the settings say. Only a wallpaper is more than that
            last = "" if any(values.get("BackPicFileName") or values.get("BackMode") == "1" and values.get("BackHTMLFileName") for values in before) else "FL’s own"
        report = {
            "fls": self._fl.installed() if self._folder or self._fl.ASKS else [], "themes": [],
            "revision": skin["revision"], "wearing": skin["name"] or "", "step": step, "why": why,
            "before": re.sub(r"(?i)\.flstheme$", "", re.split(r"[\\/]", last)[-1]),
            **({"moves": True} if self._moves() else {}),  # FL plays animated backgrounds here (api/motion.py)
        }
        if report != self.report:
            self.report = report
            self.on_change()

    # Memory

    def _remember(self) -> bool:
        """Not (False) while another program has the file, like a backup or a virus scanner. That's no reason to forget all of it."""
        self._saved = ""
        try:
            text = self._path.read_text(encoding="utf-8")
            found = json.loads(text)
            if set(found) == set(self._memory) and all(isinstance(found[each], dict) for each in ("themes", "folders")):
                self._memory, self._saved = found, text
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as error:
            if isinstance(error, PermissionError) and self._held:
                self._held -= 1
                return False
            log.warning("Forgot the FL themes, because %s can't be read (%s)", self._path, error)
        return True

    def _save(self) -> None:
        text = json.dumps(self._memory)
        if text == self._saved or not (self._memory["skin"] or self._saved):
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        put_on_disk(temporary)
        temporary.replace(self._path)
        self._saved = text
