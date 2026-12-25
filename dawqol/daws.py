"""Recognise running DAWs and split their windows into main / plugin / other."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Pattern, Tuple

from .backends import Window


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
        title_suffix=re.compile(r"\s+[-–]\s+Ableton Live\b.*$", re.I),
        plugin_classes=frozenset({"AbletonVstPlugClass", "Vst3PlugWindow"}),
        plugin_title=re.compile(r"^[^/]+/[^/]+$"),  # "Serum 2/1-Bass"
    ),
    DawSpec(
        key="fl",
        name="FL Studio",
        exe=re.compile(r"FL Studio ?(\d+)?(?:\.app/|[\\/]FL[^\\/]*\.exe$)", re.I),
        main_class="TFruityLoopsMainForm",
        title_suffix=re.compile(r"(?:^|\s+[-–]\s+)FL Studio\b.*$", re.I),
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
    name = re.sub(r"\s*\[[^\]]*\]", "", name)  # Live: "Song [Song Project]"
    name = name.strip().strip("*").strip()
    name = re.sub(r"\.(als|flp)$", "", name, flags=re.I)
    return "" if name.lower() == "untitled" else name


def _main_window(spec: DawSpec, windows: List[Window]) -> Optional[Window]:
    for window in windows:
        if window.window_class == spec.main_class or (
            not window.window_class and spec.title_suffix.search(window.title)
        ):
            return window
    # macOS titles don't always carry the app name: use the biggest window.
    candidates = [w for w in windows if not w.window_class]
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
            found.append(
                RunningDaw(
                    spec=spec,
                    pid=pid,
                    exe=own[0].exe,
                    version=version,
                    project=parse_project(main.title, spec),
                    windows=[w for w in own if w is not main],
                )
            )
    return found
