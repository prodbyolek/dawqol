"""Themes for Ableton Live: writes their files, and has Live wear the one chosen on dawqol.com.

Every choice there has a revision, and each Live on this computer follows it once. What you pick in Live
afterwards stays. Live keeps themes in its program folder, and an update of Live drops all that aren't its own.
A Live that can't find its theme changes to its default one and forgets about the other. So everything is
remembered here as well, put back as soon as it's gone, and worn again if Live was faster.

What the dashboard hears about it is in "report". Its step is "waiting" (why: "closed", "hidden", "busy", or "allow" while a Mac
asks its owner whether we may write into Live's folder), "working", "done" or "failed" (why: "pick" when Live can't be operated
and you have to pick the theme yourself, "folder" when its file can't be written, or "allow" when the owner didn't allow it).

Knows nothing about Windows and Macs: backends/live_windows.py and live_macos.py find and operate Live.
"""

from __future__ import annotations

import errno
import hashlib
import itertools
import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from .config import data_dir, put_on_disk
from .system import download_mark, not_allowed

log = logging.getLogger(__name__)

POLL_SECONDS, SOON = 2.0, 0.5  # the second while Live is open but can't change right now
LOOK_SECONDS = 60.0  # how often to look into folders that had nothing for us
TRIES = 4  # for what should work, but didn't
HELD = 15  # looks to wait while another program has the loader's memory. After that nobody will ever read it
LONGEST = 64 * 1024  # bytes of a theme file. They have about 12,000
SPARE = "  (new)"  # for the copy of a theme that's there for a moment. Names from dawqol.com never have two spaces
MARK = 'Creator="dawqol.com"'  # in every file from here, and in the ones downloaded from the skinner

TAG = re.compile(r"""<(/?)([\w.:-]+)((?:\s+[\w:.-]+\s*=\s*(?:"[^"]*"|'[^']*'))*)\s*(/?)>""")
VALUE = re.compile(r"""\sValue\s*=\s*["']([^"']*)["']""")
COLOUR = re.compile(r"#[0-9a-f]{6}([0-9a-f]{2})?", re.ASCII | re.IGNORECASE)
BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]|^[. ]|[. ]$|^(con|prn|aux|nul|(com|lpt)[\d¹²³])(\..*)?$', re.IGNORECASE)
DIGITS = re.compile(r"[0-9]{2}(?=.)")  # at the start of a file's name they're only for the order, and Live doesn't show them
LIVES_OWN = re.compile(r"Default (Dark|Light) (Neutral|Cool|Warm) (Medium|High)|Classic Medium (Dark|Light)|Angst Robot"
                       r"|Immaterial|Riparian|Twenty-Four Carat|(Mid )?(Dark|Light)|Disco", re.IGNORECASE)
# The first entry in Live's list, in all of its languages. It isn't a file, so another theme could have the same name.
DEFAULT = ("Default", "Standard", "Par défaut", "Por defecto", "デフォルト", "默认")
OURS = re.compile(r" \(dawqol( \d+)?\)$")  # behind a theme's name in Live, when another one has that name already


# ---------- Theme files ----------

def is_name(name: Any) -> bool:
    """Whether it can be the name of a file, and only that: nothing from dawqol.com can point to another folder."""
    return isinstance(name, str) and 0 < len(name) <= 80 and not BAD_NAME.search(name)


def path_of(folder: Path, name: str) -> Path:
    """The file for a theme that Live should show under this name, also when that's something like "808 Night"."""
    return folder / f"{'00' if DIGITS.match(name) else ''}{name}.ask"


def shown(path: Path) -> str:
    """What Live calls this file in its list."""
    return path.stem[2:] if DIGITS.match(path.stem) else path.stem


def alike(name: str) -> str:
    """Names of which Live or Windows can only have one."""
    return unicodedata.normalize("NFC", name).casefold()


def settings(text: str):
    """Each setting in a theme file: its name, its value, and where that value is in the text.

    Groups come first, like "StandardVuMeter.Maximum".
    """
    path: List[str] = []
    for tag in TAG.finditer(text):
        closing, name, attributes, alone = tag.groups()
        if closing:
            if path:
                path.pop()
            continue
        value = VALUE.search(attributes)
        if value and path[1:2] == ["Theme"]:  # Live 10 has another format: not worth it
            start = tag.start(3) + value.start(1)
            yield ".".join(path[2:] + [name]), value.group(1), start
        if not alone:
            path.append(name)


def written(value: Any, standard: str) -> Optional[str]:
    """A value the way Live writes it, or None when it doesn't suit this setting."""
    if COLOUR.fullmatch(standard):
        return value if isinstance(value, str) and COLOUR.fullmatch(value) else None
    if standard in ("true", "false"):
        return str(value).lower() if isinstance(value, bool) else None
    if type(value) in (int, float) and 0 <= value <= 255:
        return f"{value:.4f}".rstrip("0").rstrip(".")
    return None


def dress(template: str, values: Dict[str, Any]) -> str:
    """One of Live's own themes with other values. What this version of Live doesn't know is left out, and
    what it knows but the theme doesn't have stays like in Live's own."""
    parts, done = [], 0
    for name, standard, start in settings(template):
        value = written(values.get(name), standard)
        if value is not None:
            parts += [template[done:start], value]
            done = start + len(standard)
    text = "".join(parts) + template[done:]
    marked = re.sub(r'\sCreator="[^"]*"', f" {MARK}", text, count=1)
    return marked if MARK in marked else text.replace("<Ableton", f"<Ableton {MARK}", 1)


def frame(text: str) -> str:
    """A theme file without its values and who made it: that's the same in everything that dress() makes out of one of Live's own."""
    return VALUE.sub("", re.sub(r'\sCreator="[^"]*"', "", text, count=1))


@dataclass(frozen=True)
class Template:
    text: str
    values: Dict[str, str]

    def difference(self, values: Dict[str, Any]) -> int:
        """How far its colours are from these, all added up."""
        pairs = [(value, self.values.get(name, "")) for name, value in values.items() if isinstance(value, str)]
        return sum(abs(int(value[at:at + 2], 16) - int(own[at:at + 2], 16))
                   for value, own in pairs if COLOUR.fullmatch(value) and COLOUR.fullmatch(own) for at in (1, 3, 5))


def templates(folder: Path) -> List[Template]:
    """The themes that came with this Live. None when it's too old, or when that's not a folder with themes."""
    paths = sorted(folder.glob("*.ask"))
    for some in ([path for path in paths if LIVES_OWN.fullmatch(path.stem)], paths):  # a future Live could rename them all
        texts = [text for text in map(read, some) if MARK not in text[:1000]]
        found = [Template(text, {name: value for name, value, _ in settings(text)}) for text in texts]
        most = max((len(each.values) for each in found), default=0)
        if most:
            return [each for each in found if len(each.values) == most]
    return []


def listed(folder: Path) -> Set[Path]:
    """The theme files in there, without our spare one."""
    return {path for path in folder.glob("*.ask") if not path.stem.endswith(SPARE)}


def read(path: Path) -> str:
    """A theme file as it is, line endings included. Empty when it can't be used."""
    try:
        return path.read_bytes().decode("utf-8") if path.stat().st_size <= LONGEST else ""
    except (OSError, ValueError):
        return ""


def nothing_in(path: Path) -> bool:
    """Whether nobody can see anything in it right now: it's gone or empty, or another program has it for a moment. Not when read() can't use
    it only because it's too big or isn't UTF-8: that's somebody's own file."""
    try:
        with path.open("rb") as file:
            return not file.read(1)
    except OSError:
        return True


def held(path: Path) -> bool:
    """Whether we may not open it right now, so that nobody knows whose it is: another program has it for itself, like Explorer while it copies
    it, or the file's rights keep us out."""
    try:
        path.open("rb").close()
        return False
    except PermissionError:
        return True
    except OSError:
        return False  # it's gone


def write(path: Path, text: str) -> None:
    """All at once, so that Live never sees half a file."""
    temporary = path.with_name("dawqol.tmp")
    temporary.write_bytes(text.encode("utf-8"))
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


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------- Live's wardrobe ----------

class Skins:
    def __init__(self, live, path: Optional[Path] = None):
        self.on_change: Callable[[], None] = lambda: None
        self._live = live
        self._path = path or data_dir() / "skins.json"
        # skin: {"revision", "name", "keep"}. themes: name -> values of everything that's in Live because of us.
        # lives: folder -> {"revision": the last one it followed, "by_hand": whether you had to do that yourself,
        #                   "lost": whether the file of what it wears was gone, or needs another name, "worn": the last one of ours that it put on,
        #                   "before": the theme from before ours, "files": name in Live -> fingerprint,
        #                   "checked": whether "before" was looked at again, which older loaders didn't write down,
        #                   "gone": whether the theme from before was gone after "Back", so that Live may have changed to its default one,
        #                   "folder": how it's really written, for a Live in another place than usual, which is only found while it's open}
        self._memory: Dict[str, Any] = {"skin": None, "themes": {}, "lives": {}}
        self._held = HELD
        self._remembers = self._remember()
        self._offered: Optional[dict] = None
        self._resting = True
        self._folders: List[Path] = []
        self._lives: Dict[Path, List[Template]] = {}  # the ones with themes for us, and what's in them
        self._listed: Dict[Path, Set[Path]] = {}  # all the theme files that were in those then
        self._others: List[str] = []  # files in there that are neither Live's nor ours
        self._taken: Dict[Path, set] = {}  # the names in Live that aren't ours
        self._texts: Dict[tuple, tuple] = {}  # (folder, name) -> what its file is made of, and the result
        self._blocked: set = set()  # folders that can't be written
        self._trouble: set = set()  # and what was logged about them
        self._refused: set = set()  # the ones among them that a Mac doesn't let us write into
        self._seen: Optional[set] = None  # windows of Live that were open the last time
        self._looked = 0.0
        self._failures = 0
        self.report: Dict[str, Any] = {}
        self._tell()
        self._wake = threading.Event()
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="skins", daemon=True)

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
        """What to wear: {"revision", "name", "values", "keep"}. No name means the theme from before."""
        self._offered = skin
        self._wake.set()

    def read(self, name: Any) -> str:
        """One of the themes in Live's folder, for changing it on dawqol.com."""
        return next(filter(None, (read(folder / f"{name}.ask") for folder in list(self._lives))), "") if is_name(name) else ""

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
                    log.exception("Skins don't work right now, will keep trying")
                failing = True
            self._wake.wait(SOON if self.report["why"] in ("hidden", "busy") else POLL_SECONDS)
            self._wake.clear()

    def tick(self) -> None:
        self._remembers = self._remembers or self._remember()
        if not self._remembers:
            return
        offered, self._offered = self._offered, None
        before = self._memory["skin"]
        news = offered is not None and self._accept(offered)
        running = dict(self._live.running())
        opened, self._seen = self._seen is None or set(running) - self._seen, set(running)
        known = [] if self._live.ASKS else [notes["folder"] for notes in self._memory["lives"].values() if "folder" in notes]
        folders = list(dict.fromkeys([*self._live.theme_folders(), *map(self._live.themes_of, running.values()), *map(Path, filter(os.path.isdir, known))]))
        changed = any(listed(folder) != files for folder, files in self._listed.items())
        if news or opened or folders != self._folders or changed or self._more_than_before():
            self._look_into(folders)
            self._update_files(chosen=news and (not before or before["revision"] != self._memory["skin"]["revision"]))
        skin = self._memory["skin"]
        if not skin:
            return self._tell()
        usable = {folder: self._notes(folder) for folder in self._lives if folder not in self._blocked}
        due = [(window, folder) for window, folder in ((each, self._live.themes_of(exe)) for each, exe in running.items())
               if folder in usable and (usable[folder]["lost"] or usable[folder]["revision"] != skin["revision"])]
        if due:  # with two open, the other one has its turn right after this, and one that can't change right now is the last
            return self._wear(*next((each for each in due[:-1] if not self._live.busy(each[0])), due[-1]))
        followed = [notes["by_hand"] for folder, notes in ((each, self._notes(each)) for each in self._lives)
                    if notes["revision"] == skin["revision"] and (folder in usable or not notes["lost"])]
        if followed:  # that's what counts, even when another Live is still closed
            self._tell("failed", "pick") if all(followed) else self._tell("done")
        elif usable or not self._blocked:
            self._tell("waiting", "closed")
        else:
            self._tell("failed", "allow" if self._refused else "folder")

    def _accept(self, offered: dict) -> bool:
        """Remember a new choice. Says whether it changes anything."""
        revision, name, values = offered.get("revision"), offered.get("name"), offered.get("values")
        keep = [each for each in offered.get("keep") or [] if is_name(each)]
        if type(revision) is not int or not (name is None or is_name(name)) or not isinstance(values, dict):
            log.warning("Ignoring a theme that makes no sense")
            return False
        memory, skin = self._memory, {"revision": revision, "name": name, "keep": keep}
        if skin == memory["skin"]:
            return False
        if name is not None and (not memory["skin"] or memory["skin"]["revision"] != revision):
            memory["themes"][name] = values
        memory["skin"], self._failures = skin, 0
        memory["themes"] = {each: values for each, values in memory["themes"].items() if each in keep or each == name}
        return True

    def _more_than_before(self) -> bool:
        """Whether there are themes now in a folder that had none, because that Live was still being installed. Or whether one couldn't be written,
        because another program had something in it: that only happens on Windows, and a Mac's owner would be asked again."""
        if time.monotonic() - self._looked < LOOK_SECONDS:
            return False
        self._looked = time.monotonic()
        return bool(self._blocked and not self._live.ASKS) or any(templates(folder) for folder in self._folders if folder not in self._lives)

    def _look_into(self, folders: List[Path]) -> None:
        self._folders = folders
        self._lives = {folder: found for folder, found in ((each, templates(each)) for each in folders) if found}
        for folder in self._lives:
            self._notes(folder)["folder"] = str(folder)
        ours = {path_of(folder, name) for folder in self._lives for name in self._notes(folder)["files"]}
        self._listed = {folder: listed(folder) for folder in self._lives}
        names = {path.stem for paths in self._listed.values() for path in paths if path not in ours}
        self._others = sorted((name for name in names if is_name(name) and not LIVES_OWN.fullmatch(name)), key=str.casefold)
        self._taken = {folder: {*map(alike, DEFAULT), *(alike(shown(path)) for path in paths if not self._is_ours(folder, path))}
                       for folder, paths in self._listed.items()}
        self._blocked, self._looked = set(), time.monotonic()

    def _is_ours(self, folder: Path, path: Path) -> bool:
        """Whether this file is from here. One that a friend downloaded from dawqol.com has the mark as well, but it's not in the notes.
        When a loader that's gone put it there, or one that was stopped right after that, it's what would be written now. Without any notes about
        this Live it's also ours when only its name says so, or every loader that's gone would leave one more behind."""
        name, text, notes = shown(path), read(path), self._notes(folder)
        if path != path_of(folder, name):
            return False  # somebody's own digits are in front of it
        noted = {alike(each): was for each, was in notes["files"].items()}.get(alike(name))
        if MARK not in text[:1000]:
            return bool(noted) and not text and nothing_in(path)  # like while another program has it for a moment: then ours keeps its name
        themes, plain = {alike(each): values for each, values in self._memory["themes"].items()}, OURS.sub("", name)
        if noted == fingerprint(text) or any(self._text(folder, name, themes[each]) == text for each in (alike(name), alike(plain)) if each in themes):
            return True
        if noted:
            return not download_mark(str(path))  # or else somebody has put it in the place of ours
        return plain != name and alike(plain) in themes and not notes["before"] and not notes["files"] and self._by_a_loader(folder, name)

    def _by_a_loader(self, folder: Path, name: str) -> bool:
        """Whether a loader can have made this theme, when there are no notes about it. Then it's laid out like Live's own, which one from the
        page isn't in every version of Live, and it doesn't have the mark that browsers put on their downloads. Copies of those have it, too."""
        path = path_of(folder, name)
        text = read(path)
        return MARK in text[:1000] and frame(text) in [frame(each.text) for each in self._lives[folder]] and not download_mark(str(path))

    def _notes(self, folder: Path) -> dict:
        return self._memory["lives"].setdefault(
            os.path.normcase(folder), {"revision": None, "by_hand": False, "lost": False, "worn": "", "before": "", "files": {}, "checked": True})

    def _update_files(self, chosen: bool = False) -> None:
        """Every Live gets our themes that it doesn't have yet, and loses the ones that were deleted. chosen: somebody has just picked one."""
        skin = self._memory["skin"]
        for folder in self._lives:
            notes = self._notes(folder)
            files, names = notes["files"], self._names(folder, skin["name"]) if skin else []
            there = [name for name in names if path_of(folder, name).exists()]
            if names and self._name_in(folder, skin["name"]) not in there and all(self._is_ours(folder, path_of(folder, name)) for name in there):
                notes["lost"] = True  # its file is gone, or somebody else's has that name in Live now
            if skin and notes["revision"] != skin["revision"] and notes["worn"] in files and not path_of(folder, notes["worn"]).exists():
                notes["lost"] = True  # Live changes to its own default one when it starts without it, also when it's back by then
            if not notes["worn"] and notes["before"] and alike(notes["before"]) not in {*map(alike, DEFAULT), *(alike(shown(path)) for path in self._listed[folder])}:
                notes["gone"] = True  # the same after "Back", with the theme from before. Nothing of ours needs to go on again
            believed = folder not in self._refused and any(path_of(folder, name).exists() for name in files)  # so nobody is asked
            if not self._let_in(folder, chosen):
                self._refused.add(folder)
                self._blocked.add(folder)
                continue
            try:
                try:
                    self._fill(folder)
                except OSError as error:
                    if not believed or not not_allowed(error):
                        raise
                    self._refused.add(folder)  # it was allowed until the Mac was started again
                    if not self._let_in(folder, chosen):
                        raise
                    self._fill(folder)
            except OSError as error:
                if str(error) not in self._trouble:  # it's tried again and again
                    log.warning("Can't write into %s (%s)", folder, error)
                self._trouble.add(str(error))
                self._blocked.add(folder)
                if not_allowed(error):
                    self._refused.add(folder)
        self._save()

    def _let_in(self, folder: Path, chosen: bool) -> bool:
        """Whether we can write into it. On a Mac somebody has to allow that, and again after every update of Live. They're only asked when they
        have just picked a theme, or when theirs was there and is gone. Trying it without that would show them a warning."""
        notes = self._notes(folder)
        files = notes["files"]
        there = [name for name in files if path_of(folder, name).exists()]
        if not self._live.ASKS or not self._memory["themes"] or there and folder not in self._refused:
            return True
        if self._memory["skin"]["name"] and (chosen or not there and (files or not notes.get("asked"))):
            notes["asked"] = True
            self._tell("waiting", "allow")
            if self._live.let_in(folder):
                self._refused.discard(folder)
                return True
            if not there:
                files.clear()  # so nobody is asked again before they pick another one
        return False

    def _fill(self, folder: Path) -> None:
        skin, notes = self._memory["skin"], self._notes(folder)
        for path in folder.glob(f"*{SPARE}.ask"):
            path.unlink()  # left over when something went wrong
        there = {path.name for path in folder.glob("*.ask")}  # Windows finds a file in any case, but Live shows this one
        for name, values in self._themes(folder).items():
            path, text = path_of(folder, name), self._text(folder, name, values)
            if path.name not in there or read(path) != text:
                if path.exists() and (held(path) or (MARK not in read(path)[:1000] and not nothing_in(path))):
                    # Nobody knows whose it is while another program has it. And when nobody could see into it at the look, something that isn't
                    # from here can have come since. Like a locked folder, it's left alone and looked at again later.
                    raise OSError(errno.EBUSY, "Another program has it, or it's somebody else's", str(path))
                write(path, text)
            notes["files"][name] = fingerprint(text)
        if skin and notes["revision"] == skin["revision"] and not notes["lost"]:
            self._clear(folder)

    def _clear(self, folder: Path) -> None:
        """Takes away what was deleted or renamed on dawqol.com. Live changes to its default theme when it can't find
        the one it wears, so that has to wait until it wears the next one."""
        notes, themes = self._notes(folder), self._themes(folder)
        files, kept = notes["files"], {alike(name) for name in themes}  # the same file, also when only big and small letters differ
        worn = self._names(folder, self._memory["skin"]["name"]) if notes["by_hand"] else []  # maybe still under its old name
        for name in [each for each in files if each not in themes]:
            path = path_of(folder, name)
            if alike(name) not in kept and fingerprint(read(path)) == files[name]:  # or else someone changed it, so it isn't ours any more
                if name in worn:
                    continue
                path.unlink()
            del files[name]

    def _themes(self, folder: Path) -> Dict[str, Dict[str, Any]]:
        return {self._name_in(folder, name): values for name, values in self._memory["themes"].items()}

    def _text(self, folder: Path, name: str, values: Dict[str, Any]) -> str:
        key, parts = (folder, name), (self._lives[folder], values)
        if self._texts.get(key, ())[:2] != parts:  # choosing the closest one of Live's own takes a while
            closest = min(self._lives[folder], key=lambda each: each.difference(values))
            self._texts[key] = (*parts, dress(closest.text, values))
        return self._texts[key][2]

    def _names(self, folder: Path, name: Optional[str]) -> List[str]:
        """What this theme has been called in this Live so far."""
        return [each for each in self._notes(folder)["files"] if name in (each, OURS.sub("", each))]

    def _name_in(self, folder: Path, name: str) -> str:
        """The theme's name in this Live, where somebody else's or another one of ours can already have it. It keeps the one it has until its file
        is gone: Live may be wearing it."""
        taken = self._taken[folder] | {alike(each) for each in self._memory["themes"] if each != name}
        had = sorted(self._names(folder, name), key=lambda each: (each != self._notes(folder)["worn"], each != name))
        new = (f"{name} (dawqol {number})" for number in itertools.count(2))
        names = itertools.chain((each for each in had if path_of(folder, each).exists()), (name, f"{name} (dawqol)"), new)
        return next(each for each in names if alike(each) not in taken)

    def _before(self, folder: Path) -> str:
        """What "Back" brings in this Live: the theme from before ours, or Live's default one when that isn't there any more."""
        notes, skin = self._notes(folder), self._memory["skin"]
        if skin and not notes.setdefault("checked", False):  # written by an older loader, which took one of ours for theirs when its memory was gone
            named = {alike(notes["before"]), alike(OURS.sub("", notes["before"]))} & {*map(alike, [*skin["keep"], *self._memory["themes"]])}
            if named and self._by_a_loader(folder, notes["before"]):
                notes["before"] = DEFAULT[0]
            notes["checked"] = True
        before = notes["before"] or notes["worn"] and DEFAULT[0]  # an older loader put ours on without writing down what was on before
        return before if not before or alike(before) in self._taken[folder] else DEFAULT[0]

    def _wear(self, window: int, folder: Path) -> None:
        skin, notes = self._memory["skin"], self._notes(folder)
        if not skin["name"] and not self._before(folder):
            return self._followed(folder)  # it never wore one of ours
        why = self._live.busy(window)
        if why:
            return self._tell("waiting", why)
        self._tell("working")
        name = self._name_in(folder, skin["name"]) if skin["name"] else self._before(folder)
        spare = name + SPARE
        there = {shown(path) for path in folder.glob("*.ask")}
        theirs = there - {*notes["files"]}
        again = notes["revision"] == skin["revision"]  # only because it was lost, so what you picked since then stays
        try:
            for needed in (skin["name"] and notes["worn"] == name, skin["name"]):  # the second time only when you picked ours yourself
                if needed:
                    write(path_of(folder, spare), read(path_of(folder, name)))
                before = self._live.wear(window, name, spare if needed else "", theirs if again else ())
                if needed or before != name:
                    break
            yours = again and before in theirs
            fell_back = before not in theirs and (again or notes["lost"] or notes.get("gone") or notes["worn"] and notes["worn"] not in there)  # it didn't find what it wore
            named = {alike(before), alike(OURS.sub("", before))} & {*map(alike, [*skin["keep"], *self._memory["themes"]])}  # like a theme on dawqol.com
            forgotten = (not notes["before"] and named and alike(before) != alike(skin["name"] or "")  # a friend's of this name stays the one from before
                         and self._by_a_loader(folder, before))  # it's from here, by a loader that's gone
            if before and before not in notes["files"] and before != spare and not yours and not (fell_back and notes["before"] in theirs) and not forgotten:
                notes["before"] = before
            notes["before"] = notes["before"] or DEFAULT[0]  # nobody knows it any more
            log.info("Live wears %s", before if yours else name)
            notes["worn"] = name if skin["name"] else ""
            self._followed(folder)
        except self._live.Busy:
            return self._tell("waiting", "busy")
        except self._live.Unable as reason:
            log.warning("This theme has to be picked by hand: %s (%s)", name, reason)
            self._followed(folder, by_hand=True)
        except OSError as error:
            self._failures += 1
            if not_allowed(error):
                self._refused.add(folder)
                if self._failures == 1 and self._let_in(folder, True):
                    return self._tell("waiting", "busy")
                self._blocked.add(folder)
                return self._tell("failed", "allow")
            log.warning("Live didn't change its theme, try %s (%s)", self._failures, error)
            if self._failures < TRIES:
                return self._tell("waiting", "busy")
            self._followed(folder, by_hand=True)
        try:
            path_of(folder, spare).unlink(missing_ok=True)
        except OSError:
            pass

    def _followed(self, folder: Path, by_hand: bool = False) -> None:
        self._notes(folder).update(revision=self._memory["skin"]["revision"], by_hand=by_hand, lost=False, gone=False)
        self._failures, self._trouble = 0, set()
        try:
            self._clear(folder)
        except OSError as error:
            log.warning("Can't delete from %s (%s)", folder, error)
        self._save()
        self._wake.set()  # tells the dashboard, and looks after the other Lives

    def _tell(self, step: str = "", why: str = "") -> None:
        skin = self._memory["skin"] or {"revision": None, "name": ""}
        report = {
            "lives": [self._live.name_of(folder) for folder in self._lives], "themes": self._others[:50],
            "revision": skin["revision"], "wearing": skin["name"] or "", "step": step, "why": why,
            "before": next(filter(None, [self._before(folder) for folder in self._lives]), ""),  # each one, so that older notes are all looked at first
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
            if set(found) == set(self._memory) and all(isinstance(found[each], dict) for each in ("themes", "lives")):
                self._memory, self._saved = found, text
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as error:
            if isinstance(error, PermissionError) and self._held:
                self._held -= 1
                return False
            log.warning("Forgot the themes, because %s can't be read (%s)", self._path, error)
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
