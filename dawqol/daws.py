"""Recognise running DAWs and split their windows into main / plugin / other."""

from __future__ import annotations

import os
import plistlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Pattern, Tuple

from .backends import Window

APP = re.compile(r"((?:(?!\.app/).)+\.app)/Contents/MacOS/[^/]+", re.I)  # a Mac's app itself, not another one inside of it, like Live's Max
# What the DAWs call a project without a name, in the languages they speak
UNNAMED = {"untitled", "unbenannt", "sans titre", "senza titolo", "sin título", "名称未設定", "未命名"}
# Live names the project's folder behind the song: "Song [Song Project]", or "Song  [Song Project]" with two spaces. A song's name can have brackets itself
# or half of a pair, so the same name twice is tried first. The name is then \1, which is empty otherwise
_IN_BRACKETS = r"\[(?:[^\[\]]|\[[^\[\]]*\])*"
LIVES_FOLDER = re.compile(rf"^(.+?)\s+\[\1 Project\]\*?$|\s+(?:{_IN_BRACKETS} Project\]|(?<=\s\s){_IN_BRACKETS}\])\*?$")


@dataclass(frozen=True)
class DawSpec:
    key: str  # what settings and shortcuts.json call it
    name: str  # also the name of its logo in logos.json
    exe: Pattern  # group 1 captures the version
    bundle: str  # what a Mac calls it, even when somebody renamed the app
    main_class: str
    title_suffix: Pattern
    plugin_classes: frozenset
    sound_class: str = ""  # may be titled after a sample file, so never show that title
    plugin_title: Optional[Pattern] = None  # marks plugin windows where classes don't exist
    native: Dict[str, str] = field(default_factory=dict)
    busy_title: Optional[Pattern] = None  # the main window's title while it says what it's doing: the project stays what it was


DAWS = [
    DawSpec(
        key="live",
        name="Ableton Live",
        exe=re.compile(r"Ableton Live (\d+)[^\\/]*\.(?:exe$|app/)", re.I),
        bundle="com.ableton.live",
        main_class="Ableton Live Window Class",
        title_suffix=re.compile(r"\s+[-–]\s+Ableton Live\b(?!.*\s[-–]\s+Ableton Live\b).*$", re.I),  # only the last one, a song's name can have it too
        plugin_classes=frozenset({"AbletonVstPlugClass", "Vst3PlugWindow"}),
        plugin_title=re.compile(r"^[^/]+/.+$"),  # "Serum 2/1-Bass". A track's name can have more slashes
        native={"dawqol monitor": ""},  # our own, for the meters. It's no work on a song
    ),
    DawSpec(
        key="fl",
        name="FL Studio",
        exe=re.compile(r"FL Studio ?(\d+)?(?:\.app/|[\\/]FL[^\\/]*\.exe$)", re.I),
        bundle="com.image-line.flstudio",
        main_class="TFruityLoopsMainForm",
        title_suffix=re.compile(r"(?:^|\s+[-–]\s+)FL Studio\b(?!.*\s[-–]\s+FL Studio\b).*$", re.I),
        plugin_classes=frozenset({"TWrapperPluginForm"}),  # see backends/windows.py
        sound_class="TPluginForm",
        native={
            "fruity wrapper": "",  # a plugin that is still loading
            "dawqol monitor": "",
            "browser": "Browsing for sounds",
            "piano roll": "Writing melodies in the Piano Roll",
            "playlist": "Arranging in the Playlist",
            "mixer": "Mixing in the Mixer",
            "channel rack": "Making a beat in the Channel Rack",
        },
        busy_title=re.compile(r"^Rendering:"),  # "Rendering: 17/17 - FL Studio 2025" while it exports. No file's name has a colon
    ),
]


_read: Dict[str, Tuple[int, str, str]] = {}


def about_app(app: str) -> Tuple[str, str]:
    """The identifier and the version of an app on a Mac, as it says itself. Empty when it can't be read."""
    path = os.path.join(app, "Contents", "Info.plist")
    try:
        changed = os.stat(path).st_mtime_ns  # a DAW is updated while we run
        if _read.get(app, ())[:1] != (changed,):
            with open(path, "rb") as file:
                about = plistlib.load(file)
            _read[app] = changed, str(about.get("CFBundleIdentifier", "")), str(about.get("CFBundleShortVersionString", ""))
        return _read[app][1:]
    except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
        return "", ""


def recognise(exe: str) -> Optional[Tuple[DawSpec, str]]:
    """The DAW this program is, and its version."""
    if ".app/" in exe.lower():
        app = APP.fullmatch(exe)
        if not app:
            return None
        bundle, version = about_app(app.group(1))
        if bundle:
            spec, number = next((spec for spec in DAWS if spec.bundle == bundle), None), re.match(r"\d*", version).group()
            if spec and spec.key == "fl" and len(number) == 2 and number > "21":
                number = f"20{number}"  # inside it's 26, everywhere else FL Studio 2026
            return spec and (spec, number)
    for spec in DAWS:
        match = spec.exe.search(exe)
        if match:
            return spec, match.group(1) or ""
    return None


@dataclass(frozen=True)
class RunningDaw:
    spec: DawSpec
    pid: int
    exe: str
    version: str
    project: str  # "" when unsaved
    windows: List[Window]  # everything except the main window
    main: Optional[Window] = None  # Live's settings are the same kind of window, but smaller
    busy: bool = False  # the main window's title says what the DAW is doing: FL Studio while it exports

    @property
    def full_name(self) -> str:
        return f"{self.spec.name} {self.version}".strip()

    def is_plugin_window(self, window: Window) -> bool:
        if window.window_class:
            return window.window_class in self.spec.plugin_classes
        return bool(self.spec.plugin_title and self.spec.plugin_title.match(window.title))


def parse_project(title: str, spec: DawSpec) -> str:
    name = spec.title_suffix.sub("", title)
    if name != title and spec.key == "live":  # on a Mac Live only says "Song", and then brackets are part of the name
        name = LIVES_FOLDER.sub(r"\1", name)
    name = name.strip().strip("*").strip()
    name = re.sub(r"\.(als|flp)$", "", name, flags=re.I)
    return "" if name.lower() in UNNAMED else name


def _main_window(spec: DawSpec, windows: List[Window]) -> Optional[Window]:
    """Live's settings and dialogs are the same kind of window, but only the main one says "Song - Ableton Live 12 Suite"."""
    titled = [w for w in windows if w.window_class in (spec.main_class, "") and spec.title_suffix.search(w.title)]
    # macOS titles don't always carry the app name: use the biggest window.
    candidates = titled or [w for w in windows if w.window_class == spec.main_class] or [w for w in windows if not w.window_class]
    return max(candidates, key=lambda w: w.area, default=None)


def find_daws(windows: List[Window]) -> List[RunningDaw]:
    by_pid: Dict[int, List[Window]] = {}
    for window in windows:
        by_pid.setdefault(window.pid, []).append(window)

    found = []
    for pid, own in by_pid.items():
        known = recognise(own[0].exe)
        if not known:
            continue
        spec, version = known
        main = _main_window(spec, own)
        if main:  # otherwise it is still on its splash screen
            # A dialog that's there before the main window isn't called like a song. On a Mac that's all that Live's main window says
            only_dialogs = spec.key == "live" and main.exe.lower().endswith(".exe") and not spec.title_suffix.search(main.title)
            found.append(
                RunningDaw(
                    spec=spec,
                    pid=pid,
                    exe=own[0].exe,
                    version=version,
                    project="" if only_dialogs else _project(pid, main.title, spec),
                    windows=[w for w in own if w is not main],
                    main=main,
                    busy=bool(spec.busy_title and spec.busy_title.search(main.title)),
                )
            )
    for gone in set(_projects) - set(by_pid):  # closed
        _projects.pop(gone, None)
    return found


_projects: Dict[int, str] = {}  # pid -> the project's name that its title said last


def _project(pid: int, title: str, spec: DawSpec) -> str:
    """The project's name in the main window's title. While the title says what the DAW is doing, the name it said before."""
    if spec.busy_title and spec.busy_title.search(title):
        return _projects.get(pid, "")
    name = _projects[pid] = parse_project(title, spec)
    return name
