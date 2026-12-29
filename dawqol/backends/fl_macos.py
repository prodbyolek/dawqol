"""FL Studio on a Mac: where its themes are, and its settings.

A Mac has no registry, so FL brings one along: ~/Library/Preferences/Image-Line/reg.xml, with the same keys as on Windows, for all of its
versions. FL has all of it in memory while it's open and writes it when it closes, so it's only changed while FL is closed. If FL can't read
it, it starts with an empty one and every setting is gone. That's why a change only touches the few values that it's about.

An open FL can't be operated here: its controls are nothing that other programs could see or press. So somebody picks the theme in its
settings, or FL wears it once it was closed.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from xml.parsers import expat
from xml.sax.saxutils import escape, quoteattr

from ..config import data_dir

FILE = Path.home() / "Library" / "Preferences" / "Image-Line" / "reg.xml"
ROOT = r"Software\Image-Line"
BUNDLE = "com.image-line.flstudio"
FIRST = 21  # themes are there since FL Studio 21
CAN_PICK = False
ASKS = True  # its folder is in Documents, and macOS asks the person before a program may look in there
TEXT = "2"  # FL keeps these settings as text, also the numbers


class Busy(Exception):
    """Not now, but worth another try later."""


class Unable(Exception):
    """Someone has to pick the theme by hand."""


# ---------- FL's registry ----------

@dataclass
class _Part:
    """A key or a value, and where it is in the file."""
    tag: str
    name: str = ""
    kind: str = ""  # of a value: 1 is a number, 2 text, 3 bytes
    start: int = 0
    inside: int = 0  # right behind its opening tag
    end: int = 0
    text: str = ""
    parts: List["_Part"] = field(default_factory=list)

    def find(self, tag: str, name: str) -> Optional["_Part"]:
        """FL takes the first one with that name too, and doesn't tell big letters from small ones."""
        return next((part for part in self.parts if part.tag == tag and part.name.casefold() == name.casefold()), None)


class Registry:
    def __init__(self, data: bytes):
        """Raises ValueError when FL couldn't read it either."""
        self._data = data
        self._all = _Part("")
        path, waiting = [self._all], []
        parser = expat.ParserCreate()

        def here() -> int:  # where one thing begins, the one before it has ended
            if waiting:
                part, what = waiting.pop()
                setattr(part, what, parser.CurrentByteIndex)
            return parser.CurrentByteIndex

        def opened(tag: str, about: Dict[str, str]) -> None:
            part = _Part(tag, about.get("Name", ""), about.get("Type", ""), here())
            path[-1].parts.append(part)
            path.append(part)
            waiting.append((part, "inside"))

        def closed(_: str) -> None:
            here()
            waiting.append((path.pop(), "end"))

        def written(text: str) -> None:
            here()
            path[-1].text += text

        parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = opened, closed, written
        parser.DefaultHandler = lambda _: here() and None
        try:
            parser.Parse(data, True)
        except expat.ExpatError as error:
            raise ValueError(str(error)) from error
        if waiting:
            waiting.pop()[0].end = len(data)

    def _homes(self, part: Optional[_Part] = None) -> Iterator[_Part]:
        """FL has HKEY_CURRENT_USER inside another key."""
        for each in (part or self._all).parts:
            if each.tag == "Key" and each.name.upper() == "HKEY_CURRENT_USER":
                yield each
            elif each.tag in ("XMLReg", "Key"):
                yield from self._homes(each)

    def _key(self, path: str) -> Optional[_Part]:
        for part in self._homes():
            for name in path.split("\\"):
                part = part and part.find("Key", name)
            if part:
                return part
        return None

    def has(self, path: str) -> bool:
        return self._key(path) is not None

    def keys(self, path: str) -> List[str]:
        """The names of the keys in this one."""
        key = self._key(path)
        return [part.name for part in key.parts if part.tag == "Key"] if key else []

    def values(self, path: str) -> Dict[str, str]:
        key = self._key(path)
        return {part.name: part.text for part in reversed(key.parts) if part.tag == "Value"} if key else {}

    def value(self, path: str, name: str) -> Optional[str]:
        key = self._key(path)
        found = key and key.find("Value", name)
        return found.text if found else None

    def everything(self) -> Dict[Tuple[str, ...], Any]:
        """For telling what a change changed."""
        found: Dict[Tuple[str, ...], Any] = {}

        def look(part: _Part, path: Tuple[str, ...]) -> None:
            for each in part.parts:
                where = (*path, each.name.casefold())
                found.setdefault((each.tag, *where), []).append((each.kind, each.text if each.tag == "Value" else ""))
                look(each, where)

        look(self._all, ())
        return found

    def changed(self, changes: Dict[str, Dict[str, Optional[str]]]) -> bytes:
        """The file with other values. None takes one away. What isn't there gets no new keys: that version of FL is gone."""
        edits: List[Tuple[int, int, bytes]] = []
        for path, values in changes.items():
            key = self._key(path)
            if not key:
                continue
            alone = self._data[key.start:key.end].endswith(b"/>")
            line = self._data[self._data.rfind(b"\n", 0, key.start) + 1:key.start]
            indent = b"\n" + line + b"  " if not line.strip() else b""
            new = b""
            for name, value in values.items():
                there = key.find("Value", name)
                written = b"" if value is None else (
                    f"<Value Name={quoteattr(name)} Type={quoteattr(TEXT)}>{escape(value)}</Value>".encode("ascii", "xmlcharrefreplace"))
                if not there:
                    new += indent + written if written else b""
                elif value is None:
                    before = len(self._data[:there.start].rstrip())
                    edits.append((before, there.end, b""))
                elif (there.text, there.kind) != (value, TEXT):
                    edits.append((there.start, there.end, written))
            if new and alone:
                edits.append((key.start, key.end, self._data[key.start:key.end - 2].rstrip() + b">" + new + indent[:-2] + b"</Key>"))
            elif new:
                edits.append((key.inside, key.inside, new))
        data = self._data
        for start, end, new in sorted(edits, reverse=True):
            data = data[:start] + new + data[end:]
        return data


_read: Tuple[Any, Optional[Registry]] = (None, None)  # it's asked for every two seconds


def registry() -> Registry:
    """An empty one when FL was never open here, or when nobody can read it."""
    global _read
    try:
        found = FILE.stat()
        state = found.st_mtime_ns, found.st_size, found.st_ino
        if state != _read[0]:
            _read = state, Registry(FILE.read_bytes())
    except (OSError, ValueError):
        return Registry(b"<XMLReg/>")
    return _read[1]


def _change(changes: Dict[str, Dict[str, Optional[str]]]) -> None:
    """Raises OSError when it doesn't work. Then the file is as it was."""
    file = Path(os.path.realpath(FILE))
    try:
        written = file.stat().st_mtime_ns
        old = file.read_bytes()
        before = Registry(old)
        new = before.changed(changes)
        if new == old:
            return
        after = Registry(new)
    except ValueError as error:
        raise OSError(f"FL's settings can't be read ({error})") from error
    meant = {(path.casefold(), name.casefold()): value for path, values in changes.items() if before.has(path) for name, value in values.items()}
    was, now = before.everything(), after.everything()
    different = {each for each in {*was, *now} if was.get(each) != now.get(each)}
    if any(after.value(*each) != value for each, value in meant.items()) or not all(
            each[0] == "Value" and any("\\".join(each[1:-1]).endswith(path) and each[-1] == name for path, name in meant) for each in different):
        raise OSError("FL's settings wouldn't be right any more")
    data_dir().mkdir(parents=True, exist_ok=True)
    (data_dir() / "fl_settings.xml").write_bytes(old)  # as they were before the last change
    temporary = file.with_name("reg.xml.dawqol")
    try:
        with open(temporary, "wb") as there:
            there.write(new)
            there.flush()
            os.fsync(there.fileno())
        shutil.copymode(file, temporary)
        rewritten = temporary.stat().st_mtime_ns  # reg.xml keeps that time
        os.replace(temporary, file)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    from ..installs import wrote
    wrote(str(FILE), written, rewritten)  # so that Your DAWs doesn't take that for FL being opened


# ---------- Where FL is ----------

def _versions() -> List[Tuple[int, str]]:
    """FL's versions with themes that ran on this Mac, and their keys."""
    there = registry()
    names = [name for name in there.keys(ROOT) if name.startswith("FL Studio ") and name[10:].isdigit() and int(name[10:]) >= FIRST]
    return sorted((int(name[10:]), rf"{ROOT}\{name}\General") for name in names if any(key.casefold() == "general" for key in there.keys(rf"{ROOT}\{name}")))


def installed() -> List[str]:
    """Names of FL's versions with themes: "FL Studio 21", "FL Studio 2024" and so on."""
    return [f"FL Studio {number if number < 24 else 2000 + number}" for number, _ in _versions()]


def themes_folder() -> Optional[Path]:
    """FL's folder of themes, when FL has a user data folder here."""
    shared = Path(registry().value(rf"{ROOT}\Shared\Paths", "Shared data") or Path.home() / "Documents" / "Image-Line")
    try:
        return next((data / "Settings" / "Themes" for data in (shared / "FL Studio", shared) if (data / "Settings").is_dir()), None)
    except PermissionError:  # it's there, and whoever writes into it hears why that doesn't work
        return shared / "FL Studio" / "Settings" / "Themes"


def remember(names: Sequence[str]) -> Dict[str, Dict[str, Optional[str]]]:
    """These settings of every version, None where they aren't there."""
    there = registry()
    return {path: {name: there.value(path, name) for name in names} for _, path in _versions()}


def dress(settings: Dict[str, str]) -> None:
    """The same settings for every version."""
    _change({path: dict(settings) for _, path in _versions()})


def restore(remembered: Dict[str, Dict[str, Optional[str]]]) -> None:
    """Puts back what remember() found."""
    _change(remembered)


# ---------- An open FL ----------

def running() -> List[int]:
    from .mac import open_apps

    return [pid for pid, _ in open_apps(BUNDLE)]


def busy(_: int) -> str:
    return ""


def pick(*_: Any) -> None:
    raise Unable("FL can't be operated on a Mac")
