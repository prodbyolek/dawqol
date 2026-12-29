"""Every FL Studio and Ableton Live on this computer, for Your DAWs on dawqol.com: which version each one is, when it was last opened,
where its usual folders are, and opening one of them, or the DAW itself, when a page asks. A page only ever names a place from PLACES:
where it is, the loader finds by itself."""

from __future__ import annotations

import fnmatch
import html
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Tuple

from . import daws, system
from .backends import Window
from .config import data_dir

log = logging.getLogger(__name__)

PLACES = ("folder", "data", "projects", "backups", "templates", "renders", "recordings", "presets", "themes", "library", "settings", "crashes", "plugins")  # as in api/your_daws.py
MOST = 10  # DAWs that one computer reports, as many as api/your_daws.py lets through
LOOK_SECONDS = 60  # it looks again that often, and at once when a DAW opens or closes
MOST_FILES = 5000  # autosaves or crash reports that are counted, at most
MONTH = 30 * 86400  # crash reports count for that long
VST3_MAC = "/Library/Audio/Plug-Ins/VST3"
WRITTEN = "fl_written.json"  # when FL wrote its settings itself, from before dawqol last wrote them (wrote())
UNINSTALL = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"  # Windows' list of programs
CRASH = re.compile(r"Live (\d+)(?:\.\d+)*\.zip$", re.I)  # "Ableton Crash Report 2026-12-16 174103 Live 12.3.5.zip"
USER_LIBRARY = re.compile(r"<UserLibrary>(.*?)</UserLibrary>", re.S)  # in Live's Library.cfg
VALUE = re.compile(r'<(ProjectName|ProjectPath) Value="([^"]*)"')
# What each place is called in a sentence, like "FL Studio 2026 has no Templates folder yet."
FOLDERS = {"folder": "program", "data": "user data", "projects": "Projects", "backups": "Backup", "templates": "Templates", "renders": "Rendered",
           "recordings": "Recorded", "presets": "Presets", "themes": "Themes", "library": "User Library", "settings": "settings", "crashes": "crash reports",
           "plugins": "VST3"}


@dataclass(frozen=True)
class Install:
    """One FL Studio or Live. Its id stays the same from look to look, as long as its name does."""
    id: str  # "fl-2026", "live-12-suite"
    daw: str  # "fl" or "live"
    name: str  # "FL Studio 2026", "Live 12 Suite"
    program: str  # its .exe, or its .app on a Mac
    version: str  # "26.1.7.5654", "12.3.5", or "" when it doesn't say
    places: Dict[str, str]  # where each place of PLACES is. On Windows only those that are there; a Mac's are never looked at
    running: bool = False
    opened: Optional[int] = None  # when it was last opened, in seconds since 1970
    autosaves: Optional[dict] = None  # FL's on Windows: {"count", "newest"}
    crashes: Optional[dict] = None  # Live's reports of the last 30 days, on Windows: {"count", "newest"}


_versions: Dict[Tuple[str, float], str] = {}


def file_version(path: str) -> str:
    """The version that a program gives itself in its properties ("Product version"), like "26.1.7.5654", or Live's "12.3.5" (its fixed number is 1.0.0.1). "" when there's none, and on a Mac."""
    if sys.platform != "win32":
        return ""
    try:
        key = (str(path), os.path.getmtime(path))
    except OSError:
        return ""
    if key not in _versions:
        import ctypes
        from ctypes import wintypes
        dll, found = ctypes.WinDLL("version"), ""
        dll.GetFileVersionInfoSizeW.argtypes, dll.GetFileVersionInfoSizeW.restype = [wintypes.LPCWSTR, ctypes.c_void_p], wintypes.DWORD
        dll.GetFileVersionInfoW.argtypes, dll.GetFileVersionInfoW.restype = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL
        dll.VerQueryValueW.argtypes, dll.VerQueryValueW.restype = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)], wintypes.BOOL
        size = dll.GetFileVersionInfoSizeW(str(path), None)
        if size:
            data, fixed, length = ctypes.create_string_buffer(size), ctypes.c_void_p(), wintypes.UINT()
            if dll.GetFileVersionInfoW(str(path), 0, size, data):
                if dll.VerQueryValueW(data, r"\VarFileInfo\Translation", ctypes.byref(fixed), ctypes.byref(length)) and length.value >= 4:
                    pairs = ctypes.cast(fixed, ctypes.POINTER(ctypes.c_ushort * (length.value // 2))).contents
                    for language, page in zip(pairs[::2], pairs[1::2]):  # its own words first: Ableton Live's fixed number is 1.0.0.1, its Product version 12.3.5
                        if dll.VerQueryValueW(data, rf"\StringFileInfo\{language:04x}{page:04x}\ProductVersion", ctypes.byref(fixed), ctypes.byref(length)) and length.value:
                            said = re.match(r"\d+(?:\.\d+)+", ctypes.wstring_at(fixed.value, length.value).strip())
                            if said:
                                found = said.group()
                                break
                if not found and dll.VerQueryValueW(data, "\\", ctypes.byref(fixed), ctypes.byref(length)) and length.value >= 52:
                    words = ctypes.cast(fixed, ctypes.POINTER(wintypes.DWORD * 13)).contents  # VS_FIXEDFILEINFO
                    if words[0] == 0xFEEF04BD:
                        found = f"{words[2] >> 16}.{words[2] & 0xFFFF}.{words[3] >> 16}.{words[3] & 0xFFFF}"
        _versions[key] = found
    return _versions[key]


# ---------- What dawqol writes into FL's settings itself ----------

def wrote(what: str, before: int, after: int) -> None:
    """backends/fl_windows.py and fl_macos.py wrote FL Studio's settings, as when a theme goes on while FL is closed: a key in Windows'
    registry, or a Mac's reg.xml. before, after: when that was last written right before and right after, as Windows or the Mac says.
    So "Last opened" goes on saying when FL wrote it, until somebody else writes it again (_by_fl)."""
    notes = _notes()
    noted = notes.get(what.casefold())
    if noted and noted["after"] == before:  # dawqol was the last one to write it then too
        before = noted["before"]
    notes[what.casefold()] = {"before": before, "after": after}
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        (data_dir() / WRITTEN).write_text(json.dumps(notes), encoding="utf-8")
    except OSError as error:
        log.warning("Your DAWs: couldn't note when FL's settings were written (%s)", error)


def _notes() -> Dict[str, dict]:
    """What wrote() noted: {what: {"before", "after"}}."""
    try:
        found = json.loads((data_dir() / WRITTEN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(found, dict):
        return {}
    return {what: noted for what, noted in found.items() if isinstance(noted, dict) and type(noted.get("before")) is int and type(noted.get("after")) is int}


def _by_fl(what: str, written: int, notes: Dict[str, dict]) -> int:
    """When FL itself last wrote this: written, unless dawqol was the last one to write it."""
    noted = notes.get(what.casefold())
    return noted["before"] if noted and noted["after"] == written else written


# ---------- What Windows says about them. Tests put folders of their own in its place ----------

def _value(path: str, name: str) -> Optional[str]:
    """A value in HKEY_LOCAL_MACHINE."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            return str(winreg.QueryValueEx(key, name)[0])
    except OSError:
        return None


def _uninstall() -> List[Tuple[str, str]]:
    """(DisplayName, InstallLocation) of each program in Windows' list of programs that says both: those for everybody, the 32-bit
    ones and this account's own."""
    import winreg
    found = []
    for hive, path in ((winreg.HKEY_LOCAL_MACHINE, UNINSTALL), (winreg.HKEY_LOCAL_MACHINE, UNINSTALL.replace("SOFTWARE\\", "SOFTWARE\\WOW6432Node\\", 1)),
                       (winreg.HKEY_CURRENT_USER, UNINSTALL)):
        try:
            with winreg.OpenKey(hive, path) as programs:
                for at in range(winreg.QueryInfoKey(programs)[0]):
                    try:
                        with winreg.OpenKey(programs, winreg.EnumKey(programs, at)) as program:
                            name = str(winreg.QueryValueEx(program, "DisplayName")[0])
                            location = str(winreg.QueryValueEx(program, "InstallLocation")[0])
                    except OSError:
                        continue
                    if name and location:
                        found.append((name, location))
        except OSError:
            continue
    return found


def _key_time(path: str) -> Optional[int]:
    """When a key in HKEY_CURRENT_USER, or one right inside it, was last written, in seconds since 1970. What dawqol wrote into one
    itself doesn't count (wrote())."""
    import winreg
    notes = _notes()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            inside, _, newest = winreg.QueryInfoKey(key)
            for at in range(inside):
                try:
                    name = winreg.EnumKey(key, at)
                    with winreg.OpenKey(key, name) as each:
                        newest = max(newest, _by_fl(rf"{path}\{name}", winreg.QueryInfoKey(each)[2], notes))
                except OSError:
                    continue
    except OSError:
        return None
    return int(newest / 1e7 - 11644473600)  # Windows counts tenths of microseconds since 1601


def _fl_data() -> Optional[Path]:
    from .backends import fl_windows
    return fl_windows.data_folder()


def _live_roots() -> List[Path]:
    from .backends import live_windows
    return [folder.parents[1] for folder in live_windows.theme_folders()]


# ---------- Small helpers ----------

def _vst3() -> Optional[Path]:
    """Where Windows keeps the VST3 plug-ins that every program finds, from the environment."""
    base = os.environ.get("CommonProgramW6432") or os.environ.get("CommonProgramFiles")
    return Path(base) / "VST3" if base else None


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")


def _programs() -> Path:
    return Path(os.environ.get("ProgramFiles") or r"C:\Program Files")


def _number(name: str) -> int:
    """The first number in a name: 2026 of "FL Studio 2026", 12 of "Live 12 Suite". 0 without one."""
    found = re.search(r"\d+", name)
    return int(found.group()) if found else 0


def _major(version: str) -> Optional[int]:
    """The first number of a version: 26 of "26.1.7.5654"."""
    found = re.match(r"\d+", version)
    return int(found.group()) if found else None


def _fl_name(version: str, fallback: str) -> str:
    """FL Studio 2026 says 26 inside, everywhere else it's 2026. dawqol/daws.py has the same rule."""
    major = _major(version)
    if major is None:
        return fallback
    return f"FL Studio {2000 + major if major > 21 else major}"


def _id(daw: str, name: str, taken: set) -> str:
    """What the page calls an install: "fl-2026", "live-12-suite", with "-2" behind a second one of the same name."""
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^(FL Studio|Live) ", "", name).lower()).strip("-")[:30]
    first = f"{daw}-{slug}" if slug else daw
    found, number = first, 2
    while found in taken:
        found, number = f"{first}-{number}", number + 1
    taken.add(found)
    return found


def _runs(folder: str, running: FrozenSet[str]) -> bool:
    """Whether one of the programs that run is in this folder, or in one inside it."""
    inside = os.path.normcase(folder) + os.sep
    return any(os.path.normcase(program).startswith(inside) for program in running)


def _counted(paths: Iterable[os.DirEntry], since: float = 0) -> dict:
    """How many of these files were changed at since or later, at most MOST_FILES, and when the newest of them was. The newest
    is looked for among all of them, also past MOST_FILES: a Backup folder with more than that still says when FL last saved."""
    count, newest = 0, 0.0
    for path in paths:
        try:
            changed = path.stat().st_mtime
        except OSError:
            continue
        if changed >= since:
            count, newest = min(count + 1, MOST_FILES), max(newest, changed)
    return {"count": count, "newest": int(newest) or None}


def _files(folder: str, wanted: Callable[[str], bool]) -> Iterator[os.DirEntry]:
    """The files in a folder whose names are wanted. On Windows os.scandir already knows when each one was changed."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if wanted(entry.name) and entry.is_file():
                        yield entry
                except OSError:
                    continue
    except OSError:
        return


def _mtime(path) -> Optional[int]:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return None


def _settings_time(path) -> Optional[int]:
    """When a file of FL's settings was last written, in seconds since 1970. What dawqol wrote into it itself doesn't count (wrote())."""
    try:
        return _by_fl(str(path), os.stat(path).st_mtime_ns, _notes()) // 10 ** 9
    except OSError:
        return None


def _there(places: dict) -> Dict[str, str]:
    """The places that are there, as text."""
    return {place: str(path) for place, path in places.items() if path and os.path.exists(path)}


def _fl_places(data: Path) -> Dict[str, Path]:
    """FL's folders in its user data, the same on Windows and on a Mac."""
    return {"data": data, "projects": data / "Projects", "backups": data / "Projects" / "Backup", "templates": data / "Projects" / "Templates",
            "renders": data / "Audio" / "Rendered", "recordings": data / "Audio" / "Recorded", "presets": data / "Presets", "themes": data / "Settings" / "Themes"}


def _ordered(found: List[dict]) -> List[Install]:
    """FL Studios first, then Lives, each the newest first, with ids that stay the same from look to look."""
    taken: set = set()
    return [Install(id=_id(each["daw"], each["name"], taken), **each) for each in sorted(found, key=lambda each: (each["daw"] != "fl", -_number(each["name"])))]


# ---------- Windows ----------

def _fl_programs(running: FrozenSet[str]) -> List[str]:
    """Each FL64.exe once: the newest one, as Image-Line's installer wrote it down; those in Program Files that have their Data
    folder beside them (an uninstall can leave the program's folder behind without it); and those that run, wherever they are."""
    runs = {os.path.normcase(program) for program in running}
    found = [_value(r"SOFTWARE\Image-Line\Shared\Paths", "FL Studio")]
    found += [str(exe) for exe in sorted((_programs() / "Image-Line").glob("FL Studio */FL64.exe")) if (exe.parent / "Data").is_dir() or os.path.normcase(str(exe)) in runs]
    found += [program for program in sorted(running) if os.path.isabs(program) and os.path.basename(program).lower() == "fl64.exe"]
    programs: Dict[str, str] = {}
    for exe in found:
        if exe and os.path.normcase(exe) not in programs and os.path.isfile(exe):
            programs[os.path.normcase(exe)] = exe
    return list(programs.values())


def _fl(exe: str, data: Optional[Path], plugins: Optional[Path], running: FrozenSet[str]) -> dict:
    version = file_version(exe)
    major = _major(version)
    places = _there({"folder": exe, **(_fl_places(data) if data else {}), "plugins": plugins})
    backups = places.get("backups")
    return {"daw": "fl", "name": _fl_name(version, Path(exe).parent.name), "program": exe, "version": version, "places": places,
            "running": _runs(os.path.dirname(exe), running), "opened": None if major is None else _key_time(rf"Software\Image-Line\FL Studio {major}"),
            "autosaves": _counted(_files(backups, lambda name: name.lower().endswith(".flp"))) if backups else None}


def _live_folders(running: FrozenSet[str]) -> List[Path]:
    """Each Live's own folder once: those with themes in ProgramData, those in Windows' list of programs (with a backslash at the
    end there), and those that run, wherever they are."""
    found = [*_live_roots(), *(Path(location) for name, location in _uninstall() if name.startswith("Ableton Live"))]
    found += [Path(program).parents[1] for program in sorted(running) if os.path.isabs(program)
              and fnmatch.fnmatch(os.path.basename(program), "Ableton Live*.exe") and fnmatch.fnmatch(Path(program).parent.name, "Program")]
    folders: Dict[str, Path] = {}
    for folder in found:
        folders.setdefault(os.path.normcase(os.path.normpath(str(folder))), folder)
    return list(folders.values())


def _live_settings(version: str) -> Optional[Path]:
    """Where this Live keeps its settings and notes: its own version's folder, or else the newest one of the same major version.
    Live leaves the older ones behind when it's updated."""
    notes = _appdata() / "Ableton"
    own = notes / f"Live {version}" / "Preferences"
    if own.is_dir():
        return own
    return max(notes.glob(f"Live {_major(version)}.*/Preferences"), key=lambda folder: _mtime(folder) or 0, default=None)


def _library(settings: Optional[Path]) -> Optional[Path]:
    """The User Library that Live's Library.cfg names."""
    if not settings:
        return None
    try:
        text = (settings / "Library.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    inside = USER_LIBRARY.search(text)
    values: Dict[str, str] = {}
    for name, value in VALUE.findall(inside.group(1) if inside else ""):
        values.setdefault(name, html.unescape(value))
    folder, name = values.get("ProjectPath", ""), values.get("ProjectName", "")
    return Path(folder) / name if name and os.path.isabs(folder) else None


def _live(root: Path, plugins: Optional[Path], running: FrozenSet[str]) -> Optional[dict]:
    programs = sorted((root / "Program").glob("Ableton Live*.exe"))
    if not programs:
        return None
    program = str(programs[0])
    version = ".".join(file_version(program).split(".")[:3])
    major = _major(version)
    settings = _live_settings(version) if version else None
    library = _library(settings) or Path.home() / "Documents" / "Ableton" / "User Library"
    places = _there({"folder": program, "library": library, "templates": library / "Templates", "settings": settings,
                     "crashes": _appdata() / "Ableton" / "Live Reports", "plugins": plugins})
    crashes = None
    if version and "crashes" in places:
        def its_own(name: str) -> bool:
            report = CRASH.search(name)
            return bool(report) and int(report.group(1)) == major

        crashes = _counted(_files(places["crashes"], its_own), since=time.time() - MONTH)
    return {"daw": "live", "name": root.name, "program": program, "version": version, "places": places, "running": _runs(str(root), running),
            "opened": _mtime(settings / "Log.txt") if settings else None, "crashes": crashes}


def find_windows(running: FrozenSet[str]) -> List[Install]:
    """Every FL Studio and Live on this PC. running: the programs of the DAWs that run, as their windows say."""
    plugins, data = _vst3(), _fl_data()
    found = [_fl(exe, data, plugins, running) for exe in _fl_programs(running)]
    found += [each for each in (_live(root, plugins, running) for root in _live_folders(running)) if each]
    return _ordered(found)


# ---------- A Mac ----------

def find_mac(running: FrozenSet[str]) -> List[Install]:
    """Every FL Studio and Live that macOS knows of. Their places are named, never looked at: FL's are in Documents and Live's
    User Library is in Music, and macOS asks the person before a program may look in there."""
    from .backends import fl_macos, mac, macos
    found = []
    for spec in daws.DAWS:
        if spec.key not in ("fl", "live"):
            continue
        for app in mac.installed(spec.bundle):
            _, version = daws.about_app(app)
            about = {"daw": spec.key, "program": app, "version": version, "running": any(program.startswith(app + "/") for program in running)}
            if spec.key == "fl":
                data = Path(fl_macos.registry().value(rf"{fl_macos.ROOT}\Shared\Paths", "Shared data") or Path.home() / "Documents" / "Image-Line") / "FL Studio"
                places = {"folder": app, **_fl_places(data), "plugins": VST3_MAC}
                found.append({**about, "name": _fl_name(version, Path(app).stem), "places": {place: str(path) for place, path in places.items()},
                              "opened": _settings_time(fl_macos.FILE)})  # FL keeps one reg.xml for every version
            else:
                library = Path.home() / "Music" / "Ableton" / "User Library"
                settings = macos.LIVES_NOTES / f"Live {version}" if version else None
                places = {"folder": app, "library": library, "templates": library / "Templates", "settings": settings, "plugins": VST3_MAC}
                found.append({**about, "name": re.sub(r"^Ableton ", "", Path(app).stem), "places": {place: str(path) for place, path in places.items() if path},
                              "opened": _mtime(settings / "Log.txt") if settings else None})
    return _ordered(found)


def find_installs(running: FrozenSet[str]) -> List[Install]:
    """Every FL Studio and Live here, MOST at most: FL Studios first, each DAW's newest first."""
    return (find_mac if system.MAC else find_windows)(running)[:MOST]


# ---------- What the site gets, and what it asks ----------

def entry(install: Install) -> dict:
    """What the site gets of one install: never where its folders are, only which of PLACES are there."""
    return {"id": install.id, "daw": install.daw, "name": install.name, "version": install.version, "running": install.running, "opened": install.opened,
            "places": [place for place in PLACES if place in install.places], "autosaves": install.autosaves, "crashes": install.crashes}


class Installs:
    """For the link (dawqol/link.py): report is what the loader tells the site, None until the first look, and command() takes the
    site's "daw" questions, which tick() answers through tell(), one after the other, on a thread of its own. on_windows comes from
    the engine's thread on each of its looks, so it only notes which DAWs run."""

    def __init__(self, find: Callable[[FrozenSet[str]], List[Install]] = find_installs, show: Optional[Callable[[str], None]] = None,
                 start: Optional[Callable[[str], None]] = None, clock: Callable[[], float] = time.monotonic):
        self.on_change: Callable[[], None] = lambda: None
        self.tell: Callable[[dict], None] = lambda message: None
        self.report: Optional[List[dict]] = None
        self._find, self._show, self._start, self._clock = find, show, start, clock
        self._found: List[Install] = []
        self._running: FrozenSet[str] = frozenset()
        self._daws: Dict[str, bool] = {}  # program -> whether it's FL Studio or Live
        self._asked: "queue.Queue[dict]" = queue.Queue()
        self._due, self._looked, self._failing = True, 0.0, False
        self._wake, self._stopping = threading.Event(), threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not self._thread:
            self._stopping.clear()
            self._thread = threading.Thread(target=self._run, name="installs", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.tick()
                self._failing = False
            except Exception:  # noqa: BLE001  the next look tries again; logged once until one works
                if not self._failing:
                    log.exception("Your DAWs: a look went wrong")
                self._failing = True
            self._wake.wait(LOOK_SECONDS)
            self._wake.clear()

    def on_windows(self, windows: List[Window]) -> None:
        if len(self._daws) > 256:
            self._daws.clear()
        running = frozenset(window.exe for window in windows if self._is_daw(window.exe))
        if running != self._running:
            self._running, self._due = running, True
            self._wake.set()

    def _is_daw(self, exe: str) -> bool:
        if exe not in self._daws:
            self._daws[exe] = daws.recognise(exe) is not None
        return self._daws[exe]

    def command(self, message: dict) -> None:
        self._asked.put(message)
        self._wake.set()

    def tick(self) -> None:
        if self.report is None:
            self._look()
        while True:
            try:
                message = self._asked.get_nowait()
            except queue.Empty:
                break
            self.tell(self.do(message))
        if self._due or self._clock() - self._looked >= LOOK_SECONDS:
            self._look()

    def _look(self) -> None:
        self._due, self._looked = False, self._clock()
        self._found = self._find(self._running)
        report = [entry(each) for each in self._found]
        if report != self.report:
            self.report = report
            self.on_change()

    def do(self, message: dict) -> dict:
        """The answer to one of the site's "daw" questions: open one of PLACES of an install that the last look found, or start
        that DAW. Nothing else, and never a path that a page sends: where each place is, only this loader knows."""
        answer = {"type": "daw", "step": "answer", "ask": message.get("ask"), "ok": False, "why": ""}
        what, place = message.get("do"), message.get("place")
        if what not in ("show", "start") or (what == "show" and place not in PLACES):
            return {**answer, "why": "That isn’t something dawqol can do there."}
        install = next((each for each in self._found if each.id == message.get("install")), None)
        if install is None:
            return {**answer, "why": "That DAW isn’t on this computer any more."}
        path = install.program if what == "start" else install.places.get(place, "")
        from . import checks
        if path and checks.is_shut(path):
            return {**answer, "why": "macOS hasn’t let dawqol look in there yet: allow it when your Mac asks, then try again."}
        if not path or not os.path.exists(path):
            if what == "start" or place == "folder":
                return {**answer, "why": "That DAW isn’t on this computer any more."}
            return {**answer, "why": f"{install.name} has no {FOLDERS[place]} folder yet."}
        from . import folders
        try:
            if what == "start":
                (self._start or folders.start_program)(path)
            else:
                (self._show or folders.show)(path)
        except OSError:
            return {**answer, "why": f"{install.name} didn’t start." if what == "start" else "That folder didn’t open."}
        return {**answer, "ok": True}
