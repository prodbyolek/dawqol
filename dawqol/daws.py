"""Recognise running DAWs and split their windows into main / plugin / other."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Pattern, Tuple

from .backends import Window

# Live names the project's folder behind the song: "Song [Song Project]", or "Song  [Song Project]" with two spaces. A song's name can have brackets itself
# or half of a pair, so the same name twice is tried first. The name is then \1, which is empty otherwise
_IN_BRACKETS = r"\[(?:[^\[\]]|\[[^\[\]]*\])*"
LIVES_FOLDER = re.compile(rf"^(.+?)\s+\[\1 Project\]\*?$|\s+(?:{_IN_BRACKETS} Project\]|(?<=\s\s){_IN_BRACKETS}\])\*?$")


@dataclass(frozen=True)
class DawSpec:
    key: str  # what settings and shortcuts.json call it
    name: str  # also the name of its logo in logos.json
    exe: Pattern  # group 1 captures the version
    main_class: str
    title_suffix: Pattern
    plugin_classes: frozenset
    sound_class: str = ""  # may be titled after a sample file, so never show that title
    plugin_title: Optional[Pattern] = None  # marks plugin windows where classes don't exist
    native: Dict[str, str] = field(default_factory=dict)


DAWS = [
    DawSpec(
        key="live",
        name="Ableton Live",
        exe=re.compile(r"Ableton Live (\d+)[^\\/]*\.(?:exe$|app/)", re.I),
        main_class="Ableton Live Window Class",
        title_suffix=re.compile(r"\s+[-–]\s+Ableton Live\b(?!.*\s[-–]\s+Ableton Live\b).*$", re.I),  # only the last one, a song's name can have it too
        plugin_classes=frozenset({"AbletonVstPlugClass", "Vst3PlugWindow"}),
        plugin_title=re.compile(r"^[^/]+/[^/]+$"),  # "Serum 2/1-Bass"
    ),
    DawSpec(
        key="fl",
        name="FL Studio",
        exe=re.compile(r"FL Studio ?(\d+)?(?:\.app/|[\\/]FL[^\\/]*\.exe$)", re.I),
        main_class="TFruityLoopsMainForm",
        title_suffix=re.compile(r"(?:^|\s+[-–]\s+)FL Studio\b(?!.*\s[-–]\s+FL Studio\b).*$", re.I),
        plugin_classes=frozenset({"TWrapperPluginForm"}),  # see backends/windows.py
        sound_class="TPluginForm",
        native={
            "fruity wrapper": "",  # a plugin that is still loading
            "browser": "Browsing for sounds",
            "piano roll": "Writing melodies in the Piano Roll",
            "playlist": "Arranging in the Playlist",
            "mixer": "Mixing in the Mixer",
            "channel rack": "Making a beat in the Channel Rack",
        },
    ),
]


def recognise(exe: str) -> Optional[Tuple[DawSpec, str]]:
    """The DAW this program is, and its version."""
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

    @property
    def full_name(self) -> str:
        return f"{self.spec.name} {self.version}".strip()

    def is_plugin_window(self, window: Window) -> bool:
        if window.window_class:
            return window.window_class in self.spec.plugin_classes
        return bool(self.spec.plugin_title and self.spec.plugin_title.match(window.title))


def parse_project(title: str, spec: DawSpec) -> str:
    name = spec.title_suffix.sub("", title)
    if spec.key == "live":
        name = LIVES_FOLDER.sub(r"\1", name)
    name = name.strip().strip("*").strip()
    name = re.sub(r"\.(als|flp)$", "", name, flags=re.I)
    return "" if name.lower() == "untitled" else name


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
                    project="" if only_dialogs else parse_project(main.title, spec),
                    windows=[w for w in own if w is not main],
                )
            )
    return found
