"""Decide what to display from the current set of windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import psutil

from .backends import Window
from .config import Config
from .daws import RunningDaw, find_daws
from .plugins import Plugin, PluginDatabase

IDLE = "Making music"
Activity = Tuple[str, Optional[Plugin]]  # what to say, and the plugin it's about


@dataclass(frozen=True)
class Status:
    name: str  # "Ableton Live 12"
    details: str  # "Choosing presets in Serum 2"
    state: Optional[str]  # "Project: My Song"
    start: Optional[int]  # unix time the DAW was opened
    icon: str = ""  # the DAW's logo, a file in site/logos/
    plugin: str = ""  # "Serum 2"
    logo: str = ""  # its logo, or "" when we don't have one


def _process_start(pid: int) -> Optional[int]:
    try:
        return int(psutil.Process(pid).create_time())
    except psutil.Error:
        return None


class Tracker:
    def __init__(
        self,
        config: Config,
        process_start: Callable[[int], Optional[int]] = _process_start,
    ):
        self._process_start = process_start
        self._active_pid: Optional[int] = None
        self._start: Optional[int] = None  # only asked once: on a Mac the answer can change by a second
        # (pid, window title, activity, time last focused)
        self._last: Optional[Tuple[int, str, Activity, float]] = None
        self.configure(config)

    def configure(self, config: Config) -> None:
        self.config = config
        self.database = PluginDatabase(config.custom_plugins, config.plugins)

    def update(self, windows: List[Window], now: float) -> Optional[Status]:
        """Return what to show, or None when no DAW is running."""
        daw = self._pick_daw(find_daws(windows), windows)
        if daw is None:
            self._active_pid = self._last = None
            return None
        if daw.pid != self._active_pid or self._start is None:
            self._start = self._process_start(daw.pid)
        self._active_pid = daw.pid
        show_project = self.config.show_project_name and daw.project
        details, plugin = self._activity(daw, now)
        return Status(
            name=daw.full_name,
            details=details,
            state=f"Project: {daw.project}" if show_project else None,
            start=self._start,
            icon=self.database.daw_logo(daw.spec.name),
            plugin=plugin.name if plugin else "",
            logo=self.database.logo(plugin) if plugin else "",
        )

    def _pick_daw(self, daws: List[RunningDaw], windows: List[Window]) -> Optional[RunningDaw]:
        """Prefer the focused DAW, then the one already showing, then the front-most."""
        focused = {w.pid for w in windows if w.focused}
        for wanted in (focused, {self._active_pid}):
            for daw in daws:
                if daw.pid in wanted:
                    return daw
        return daws[0] if daws else None

    def _activity(self, daw: RunningDaw, now: float) -> Activity:
        for window in daw.windows:
            if window.focused:
                activity = self.describe_window(daw, window)
                if activity:
                    self._last = (daw.pid, window.title, activity, now)
                    return activity

        if self._last:
            pid, title, activity, seen = self._last
            still_open = any(w.title == title for w in daw.windows)
            if pid == daw.pid and still_open and now - seen <= self.config.hold_seconds:
                return activity
        return IDLE, None

    def describe_window(self, daw: RunningDaw, window: Window) -> Optional[Activity]:
        """The activity in one window, or nothing for dialogs and the like."""
        lowered = window.title.lower()
        for prefix, text in daw.spec.native.items():
            if lowered.startswith(prefix):
                return (text, None) if text else None

        plugin = self.database.identify(window.title)
        sure = daw.is_plugin_window(window)
        if window.window_class and not sure:
            # "Massive Kick" is a sample and "Export Video" a dialog, so here the whole title has to match.
            if not plugin or not plugin.known or not self.database.whole(plugin, window.title):
                return ("Shaping a sound", None) if window.window_class == daw.spec.sound_class else None
        if plugin is None or not (plugin.known or (sure and self.config.show_unknown_plugins)):
            return None
        return self.database.describe(plugin), plugin
