"""Where somebody's DAWs keep projects, as the DAWs noted it themselves: their own folders, the ones added to their browsers, and
those of the projects that were opened last.

The Cleaner reads the projects there, because a sample that one of them needs isn't left over. It changes nothing in them, and
takes none of these folders away when it's empty.
"""

from __future__ import annotations

import html
import logging
import os
import re
import sys
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, List, Set, Tuple

from . import system
from .checks import is_shut, known_as, open_quietly
from .folders import inside, is_hidden, real_path

log = logging.getLogger(__name__)

FL_KEY = r"Software\Image-Line"
MOST_NOTES = 4 * 1024 ** 2  # of a file with notes
MOST_LOOKS = 1000  # into folders, to see whether others have projects too
SONGS = (".flp", ".als")
PROJECT = re.compile(r'(?:[A-Za-z]:[\\/]|/)[^\x00-\x1f"<>|*?\ufffd]{1,400}?\.(?:flp|als)(?![A-Za-z0-9])', re.I)
if system.MAC:  # where paths begin there. Three of the others can be in a name
    PROJECT = re.compile(r'/(?:Users|Volumes|Applications|Library|private|var|tmp|opt|usr|home)/[^\x00-\x1f"<>\ufffd]{1,400}?\.(?:flp|als)(?![A-Za-z0-9])', re.I)
FOLDER = re.compile(r'<(?:UserFolderInfo\b[^>]*?\bPath|ProjectPath\b[^>]*?\bValue)="([^"]+)"')


def daw_places() -> Tuple[List[str], List[str]]:
    """Folders that are there, each once. One can be inside another. And those on a drive that isn't there, like an external one."""
    found: Set[str] = set()
    for look in (documents_places, fl_places, live_places):
        try:
            found.update(look())
        except Exception:  # notes of a program that isn't ours: a new version may write them in another way
            log.exception("Couldn't read where projects are")
    songs, drives = {path for path in found if path.lower().endswith(SONGS)}, {drive_of(path) for path in found}
    drives -= set(filter(os.path.isdir, drives))  # each is only asked for once: one in a network can take long to say no
    having = lru_cache(maxsize=None)(with_projects)  # many songs are in the same folders
    found = found.difference(songs).union(*({home} if drive_of(home) in drives else with_the_others(home, having) for home in set(map(project_home, songs))))
    away = sorted((path for path in found if drive_of(path) in drives), key=len)
    real, too_much = {known_as(path): path for path in map(real_path, found.difference(away)) if os.path.isdir(path) or is_shut(path)}, holds_everything()
    return [real[key] for key in sorted(real) if key[0] not in too_much], [path for at, path in enumerate(away) if not any(inside(path, each) for each in away[:at])]


def drive_of(path: str) -> str:
    return system.drive_of(path) if system.MAC else os.path.splitdrive(path)[0].upper() + os.sep


def holds_everything() -> Set[str]:
    """What holds everything somebody has isn't a place for projects: that would be a search through the whole computer."""
    return {system.key(os.path.realpath(path)) for path in (Path.home(), Path.home().parent, os.environ.get("SystemDrive", "") + os.sep, *(["/Volumes"] if system.MAC else []))}


def project_home(path: str) -> str:
    """The folder where the other projects are too. Live makes one for each set ("Song Project"), and FL can do that as well."""
    folder, name = os.path.split(path)
    if os.path.basename(folder).lower() == "backup":
        folder = os.path.dirname(folder)
    own, stem = os.path.basename(folder).casefold(), os.path.splitext(name)[0].casefold()
    home = os.path.dirname(folder) if own.endswith(" project") or own and stem.startswith(own) else folder
    return folder if system.key(home) in holds_everything() else home


def with_the_others(home: str, having: Callable[[str], Set[str]]) -> Set[str]:
    """The DAWs only note the last projects. Who sorts them by year has the older ones beside this folder, or beside the one that it's in.
    having: see with_projects."""
    more = 2  # "2026/January" is alone at first, but "2025" is beside "2026"
    for around in map(str, Path(home).parents):
        if not more or system.key(around) in holds_everything():
            break
        folders = having(around)
        if len(folders) > 1 and is_drive(around):  # it has room for a lot more than songs
            return {os.path.join(around, each) for each in folders}
        home, more = (around, 2) if len(folders) > 1 else (home, more - 1)
    return {home}


def is_drive(path: str) -> bool:
    return path == (system.drive_of(path) if system.MAC else os.path.dirname(path))


def with_projects(around: str) -> Set[str]:
    """Which folders in this one have projects. "" is this one itself, where the oldest ones often are. Maybe there's a folder for each month or
    song in them. Two are enough to know that it's sorted somehow, but of a drive it takes all."""
    having: Set[str] = set()
    waiting, enough = deque([(around, "", 0)]), MOST_LOOKS if is_drive(around) else 2
    for _ in range(MOST_LOOKS):
        if not waiting or len(having) >= enough:
            break
        folder, first, deep = waiting.popleft()  # what's higher up first
        try:
            with os.scandir(folder) as entries:
                for each in entries if first not in having else ():
                    if each.name.lower().endswith(SONGS):
                        having.add(first)
                    elif system.MAC and (each.name.startswith(".") or system.is_bundle(each.name)):  # nothing that somebody put there
                        continue
                    elif deep < 3 and each.is_dir(follow_symlinks=False) and not is_hidden(each):  # like a drive's Recycle Bin
                        waiting.append((each.path, first or each.name, deep + 1))
        except OSError:
            continue
    return having


def named_projects(path: str) -> Iterable[str]:
    """The projects that a file with notes names, whatever its format is."""
    if not os.path.isfile(path) or os.path.getsize(path) > MOST_NOTES:
        return
    with open_quietly(path) as file:
        data = file.read()
    for text in (data.decode("utf-8", "replace"), data.decode("utf-16-le", "replace"), data[1:].decode("utf-16-le", "replace")):
        yield from (os.path.normpath(match.group()) for match in PROJECT.finditer(text))


def documents_places() -> Iterable[str]:
    homes = [Path.home() / "Documents", Path.home() / "Music", *(Path(os.environ[name]) / "Documents" for name in ("OneDrive", "OneDriveConsumer") if os.environ.get(name))]
    if sys.platform == "win32":
        from .backends.fl_windows import _documents  # it can be anywhere

        homes.append(_documents())
    if system.MAC:  # iCloud Drive, and the Documents in it. They're somewhere else when somebody turned that off again
        cloud = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
        homes += [cloud, cloud / "Documents"]
    found = [str(home / name) for home in homes for name in ("Image-Line", "Ableton", "Logic", *(["GarageBand", "Audio Music Apps"] if system.MAC else []))]  # the last one has Logic's instruments
    return [os.path.dirname(each) if is_shut(each) else each for each in found]  # when macOS doesn't say what's in Documents, all of it counts as something that can't be read


def fl_places() -> Iterable[str]:
    """Folders, and the last projects."""
    if system.MAC:
        yield from _fl_places_mac()
    if sys.platform != "win32":
        return
    import winreg

    def values(path: str) -> dict:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, FL_KEY + path) as key:
                return {name: value for name, value, _ in (winreg.EnumValue(key, at) for at in range(winreg.QueryInfoKey(key)[1])) if isinstance(value, str) and value}
        except OSError:
            return {}

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, FL_KEY) as key:
            versions = [name for name in (winreg.EnumKey(key, at) for at in range(winreg.QueryInfoKey(key)[0])) if name.startswith("FL Studio")]
    except OSError:
        return
    shared = values(r"\Shared\Paths").get("Shared data")
    if shared:
        yield shared
    from .backends.fl_windows import themes_folder

    themes = themes_folder()
    if themes:
        yield from named_projects(str(themes.parent / "Browser" / "Recent files.scr"))
    for version in versions:
        yield from (value for value in values(rf"\{version}\MRU").values() if value.lower().endswith(SONGS))
        last = values(rf"\{version}\General\FruityLoopsMainForm").get("LastProjectPath")
        if last:
            yield last.rstrip("\\/")
        yield from (value for value in values(rf"\{version}\Favorite dirs").values() if os.path.isabs(value))


def _fl_places_mac() -> Iterable[str]:
    """The last projects, and folders. What FL keeps in the registry on Windows is in "reg.xml" on a Mac, with the same keys. Nobody has seen yet where it
    has the projects in there, so all that looks like the path of one counts. One too many does no harm."""
    yield from map(html.unescape, named_projects(str(Path.home() / "Library" / "Preferences" / "Image-Line" / "reg.xml")))
    from .backends.fl_macos import registry, themes_folder

    there, themes = registry(), themes_folder()
    if themes:
        yield from named_projects(str(themes.parent / "Browser" / "Recent files.scr"))
    folders = [there.value(rf"{FL_KEY}\Shared\Paths", "Shared data")]  # FL's own one can be anywhere
    for version in there.keys(FL_KEY):
        folders += [there.value(rf"{FL_KEY}\{version}\General\FruityLoopsMainForm", "LastProjectPath"), *there.values(rf"{FL_KEY}\{version}\Favorite dirs").values()]
    yield from (os.path.normpath(folder) for folder in folders if folder and os.path.isabs(folder))


def live_places() -> Iterable[str]:
    """Folders, and the last projects."""
    base = Path(os.environ["APPDATA"]) / "Ableton" if os.environ.get("APPDATA") and not system.MAC else Path.home() / "Library" / "Preferences" / "Ableton"
    if not base.is_dir():
        return
    for version in base.iterdir():
        notes = version / "Preferences" if sys.platform == "win32" else version
        library = notes / "Library.cfg"
        if library.is_file() and library.stat().st_size < MOST_NOTES:
            with open_quietly(str(library)) as file:
                yield from (os.path.normpath(html.unescape(path)) for path in FOLDER.findall(file.read().decode("utf-8", "replace")))
        yield from named_projects(str(notes / "Preferences.cfg"))
