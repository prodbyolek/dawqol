"""macOS backend.

macOS only reveals other apps' window titles to apps that have the
Screen Recording permission (System Settings > Privacy & Security).
"""

from __future__ import annotations

from typing import Dict, List

import psutil
import Quartz
from AppKit import NSWorkspace

from ..daws import recognise
from . import Window


def request_permission() -> bool:
    """True if window titles are readable; otherwise triggers the system prompt."""
    if Quartz.CGPreflightScreenCaptureAccess():
        return True
    return bool(Quartz.CGRequestScreenCaptureAccess())


def _exe(pid: int, fallback: str) -> str:
    try:
        return psutil.Process(pid).exe() or fallback
    except psutil.Error:
        return fallback


def list_windows() -> List[Window]:
    options = (
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements
    )
    infos = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    front_pid = app.processIdentifier() if app else -1

    exes: Dict[int, str] = {}
    result: List[Window] = []
    focus_assigned = False
    for info in infos:  # front to back
        pid = int(info[Quartz.kCGWindowOwnerPID])
        if pid not in exes:
            exes[pid] = _exe(pid, info.get(Quartz.kCGWindowOwnerName) or "")
        if not recognise(exes[pid]):  # what's open in other programs is none of our business
            continue
        title = info.get(Quartz.kCGWindowName) or ""
        if not title:
            continue
        bounds = info.get(Quartz.kCGWindowBounds) or {}
        area = int(bounds.get("Width", 0) * bounds.get("Height", 0))
        focused = pid == front_pid and not focus_assigned
        focus_assigned = focus_assigned or focused
        result.append(Window(pid, title, exes[pid], "", focused, area))
    return result
