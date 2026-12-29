"""Writes down what this Mac tells the loader about itself and its DAWs: "open -n /Applications/dawqol.app --args --report"

It's for finding out why something doesn't work on somebody's Mac. First it writes what's always the same, then for some minutes everything
that changes while the person uses the DAW. The file stays on this Mac, and opens when it's done: names of projects and folders are in it, so
its owner decides who gets it.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List

import psutil

from .. import __version__, install_macos
from ..config import data_dir
from ..daws import DAWS, about_app, find_daws, recognise
from ..system import mac_version
from . import fl_macos, live_macos, mac, macos
from .keys_macos import Keyboard, _TypingCheck

SECONDS = 180
EVERY = 0.5
ABOUT_WINDOWS = ("AXTitle", "AXRole", "AXSubrole", "AXIdentifier", "AXDocument", "AXMain", "AXFocused", "AXModal", "AXMinimized")
ABOUT_FOCUS = ("AXRole", "AXSubrole", "AXIdentifier", "AXTitle", "AXDescription", "AXEnabled", "AXSelectedTextRange", "AXNumberOfCharacters")
THEME_SETTINGS = ("LastThemeFilename", "BackMode", "BackPicFileName", "BackColor", "CustomBackColor")
FL_KEYS = (r"General", r"General\Theme", r"General\FruityLoopsMainForm", "MRU", "Favorite dirs")


def write(on_the_keys: Dict[str, str], seconds: float = SECONDS) -> Path:
    """Never on the main thread: macOS only keeps what's in front up to date while that one goes on."""
    path = data_dir() / "report.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", buffering=1) as file:
        def say(line: str) -> None:
            file.write(line + "\n")

        say(f"other than on a US keyboard: {on_the_keys}")
        for part in (this_mac, what_it_allows, its_daws, fl_settings, fl_menus, live_settings, the_trash, crashes):
            say(f"\n== {part.__name__.replace('_', ' ')}")
            try:
                for line in part():
                    say(line)
            except Exception:
                say(traceback.format_exc())
        say(f"\n== what changed in {seconds:.0f} seconds")
        _watch(say, seconds)
    return path


def run() -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    app, on_the_keys, done = QApplication(sys.argv[:1]), Keyboard().labels(), threading.Event()

    def work() -> None:
        try:
            subprocess.run(["/usr/bin/open", "-e", str(write(on_the_keys))], check=False)
        finally:
            done.set()

    threading.Thread(target=work, name="report", daemon=True).start()
    ends = QTimer(interval=500)
    ends.timeout.connect(lambda: done.is_set() and app.quit())  # from the main thread: on a Mac Qt hands quit() to AppKit on the thread that calls it
    ends.start()
    app.exec()


# ---------- What's always the same ----------

def this_mac() -> Iterator[str]:
    yield f"dawqol {__version__} on macOS {'.'.join(map(str, mac_version()))}, {platform.machine()}, Python {platform.python_version()}"
    for name in ("hw.model", "machdep.cpu.brand_string", "sysctl.proc_translated"):
        yield f"{name}: {_said('/usr/sbin/sysctl', '-n', name)}"
    app = install_macos.running()
    yield f"runs from {app}, opened from {install_macos.opened()}, in its place: {install_macos.settled()}"
    if app:
        yield _said("/usr/bin/codesign", "-d", "-r-", "--verbose=2", str(app))
        yield f"signature: {_said('/usr/bin/codesign', '--verify', '--strict', '--verbose=1', str(app))}"


def what_it_allows() -> Iterator[str]:
    yield f"allowed: {mac.allowed()!r}, says another process: {mac.allowed_afresh()!r}"
    yield "may ask: " + ", ".join(f"{spec.name} {mac.may_ask(spec.bundle)}" for spec in DAWS)
    yield f"a password is being typed: {mac.is_secret()}"
    if mac.allowed() == "all":
        try:
            mac.Tap(lambda *_: False).close()
            yield "keys can be looked at"
        except OSError as error:
            yield f"keys: {error}"


def its_daws() -> Iterator[str]:
    for spec in DAWS:
        for app in mac.installed(spec.bundle):
            yield f"{spec.name}: {app} {about_app(app)}"
        for pid, exe in mac.open_apps(spec.bundle):
            yield f"open: {pid} {exe}, known as {recognise(exe)}"
    for folder in live_macos.theme_folders():
        yield f"Live's themes: {folder}, {_can_list(folder)}"
    yield "Live's notes: " + ", ".join(sorted(each.name for each in macos.LIVES_NOTES.glob("*"))) if macos.LIVES_NOTES.is_dir() else "no notes of Live"


def fl_settings() -> Iterator[str]:
    there = fl_macos.registry()
    yield f"{fl_macos.FILE}: {fl_macos.FILE.stat().st_size if fl_macos.FILE.exists() else 'not there'}"
    yield f"versions: {fl_macos.installed()}, shared: {there.values(fl_macos.ROOT + chr(92) + 'Shared' + chr(92) + 'Paths')}"
    for version in there.keys(fl_macos.ROOT):
        yield f"{version}: {there.keys(fl_macos.ROOT + chr(92) + version)}"
        for key in FL_KEYS if version.startswith("FL Studio") else ():
            values = there.values("\\".join((fl_macos.ROOT, version, key)))
            shown = {name: value for name, value in values.items() if key != "General" or name in THEME_SETTINGS}
            yield f"  {key}: {len(values)} values, {shown}"
    folder = fl_macos.themes_folder()
    yield f"themes: {folder}, {_can_list(folder) if folder else ''}"
    if folder:
        for path in (folder / "__current.flstheme", folder.parent / "Browser" / "Recent files.scr"):
            yield f"{path.name}: {_can_read(path)}"


def fl_menus() -> Iterator[str]:
    """Which keys FL's menus take, and with them macOS."""
    for pid, _ in mac.open_apps(fl_macos.BUNDLE):
        if mac.may_ask(fl_macos.BUNDLE):
            yield from _menus(pid)


def live_settings() -> Iterator[str]:
    """Opens Live's Settings for a moment, as if a theme were chosen, and says what's in there."""
    for pid, _ in live_macos.running():
        yield f"busy: {live_macos.busy(pid)!r}"
        with live_macos.Chooser(pid) as chooser:
            yield f"wears {chooser.current!r}"
            for each in live_macos._inside(chooser._open):
                yield f"  {_about(each, (*ABOUT_FOCUS, 'AXValue'))}"
            mac.press(chooser._chooser)
            yield f"offers {[mac.ask(each, 'AXTitle') for each in live_macos._wait(chooser._entries, 2) or ()]}"
            mac.press(chooser._chooser)


def the_trash() -> Iterator[str]:
    """Whether dawqol can take a file back out of the Trash by itself, as Undo in the File manager and the Cleaner does. When macOS doesn't
    let it, Finder has to, and macOS asks its owner about that first. Tried with a small file of its own, which is gone again afterwards."""
    from .. import bin as trash, system

    path = data_dir() / "Trash test.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("dawqol tried whether it can take this back out of the Trash. You can delete it.\n", encoding="utf-8")
    try:
        yield f"has one: {trash.has_trash(str(path))}"
        went, there = trash.to_trash(str(path))
        yield f"into it: {went}, it said where: {bool(there)}"
        if went and there:
            try:
                system.rename(there, str(path))
                yield "back out by itself: yes"
            except OSError as error:
                yield f"back out by itself: no, {error.strerror or error} (errno {error.errno})"
                yield f"the Trash itself: {_can_list(Path(there).parent)}"
                yield f"so it's still in the Trash, called “{Path(there).name}”"
    finally:
        path.unlink(missing_ok=True)


def crashes() -> Iterator[str]:
    """What Python could still note when macOS ended the loader (tools/mac/start.py): the last time, and the time before."""
    for name in ("crash.txt", "crash-before.txt"):
        path = data_dir() / name
        if path.is_file() and path.stat().st_size:
            yield f"{name}, {time.strftime('%Y-%m-%d %H:%M', time.localtime(path.stat().st_mtime))}:"
            yield path.read_text(encoding="utf-8", errors="replace")[-6000:]


# ---------- What changes ----------

def _watch(say: Callable[[str], None], seconds: float) -> None:
    from ..config import load_config
    from ..tracker import Tracker

    tracker, started, before = Tracker(load_config()), time.monotonic(), {}  # type: Any, float, Dict[str, List[str]]
    while time.monotonic() - started < seconds:
        now: Dict[str, List[str]] = {}
        for name, look in (("in front", _in_front), ("on the screen", _on_screen), ("windows", _windows), ("focus", _focus), ("we say", lambda: _we_say(tracker))):
            try:
                now[name] = list(look())
            except mac.NoAnswer as error:
                now[name] = [f"no answer to {error}"]
            except Exception:
                now[name] = [traceback.format_exc()]
        for name, lines in now.items():
            if lines != before.get(name):
                say(f"{time.monotonic() - started:6.1f} {name}: " + ("\n         ".join(lines) or "nothing"))
        before = now
        time.sleep(EVERY)


def _in_front() -> Iterator[str]:
    pid, keyboard = mac.front(), mac.has_keyboard()
    yield f"{_exe(pid)}, keyboard: {_exe(keyboard) if keyboard != pid else 'the same'}, password: {mac.is_secret()}, allowed: {mac.allowed()!r}"


def _open() -> List[int]:
    return [pid for pid, _ in mac.open_apps(*(spec.bundle for spec in DAWS))]


def _on_screen() -> Iterator[str]:
    for pid, layer, place, name in mac.on_screen(_open()):
        yield f"{pid} layer {layer} at {place} {name!r}"


def _windows() -> Iterator[str]:
    for pid in _open():
        for window in mac.ask(mac.program(pid), "AXWindows") or ():
            yield f"{pid} at {mac.place(window)} {_about(window, ABOUT_WINDOWS)}"


def _focus() -> Iterator[str]:
    for spec in DAWS:
        for pid, exe in mac.open_apps(spec.bundle):
            if pid == mac.front():
                field = mac.ask(mac.program(pid), "AXFocusedUIElement")
                yield f"{_about(field, ABOUT_FOCUS) if field is not None else 'nothing'}, typing: {_TypingCheck._look(pid, recognise(exe)[0])}"


def _we_say(tracker) -> Iterator[str]:
    for daw in find_daws(macos.list_windows()):
        yield f"{daw.full_name}, project {daw.project!r}"
        for window in daw.windows:
            yield f"  {'*' if window.focused else ' '} {window.title!r} {window.window_class}: {tracker.describe_window(daw, window)}"


# ---------- Small things ----------

def _about(element: Any, names) -> Dict[str, Any]:
    found = {name[2:]: mac.ask(element, name) for name in names}
    return {name: value if isinstance(value, (bool, int, float)) else str(value)[:120] for name, value in found.items() if value not in (None, "")}


def _menus(pid: int) -> Iterator[str]:
    bar = mac.ask(mac.program(pid), "AXMenuBar")
    for each in live_macos._inside(bar) if bar is not None else ():
        about = _about(each, ("AXRole", "AXTitle", "AXMenuItemCmdChar", "AXMenuItemCmdModifiers", "AXMenuItemCmdVirtualKey"))
        if about.get("Title") and (about.get("Role") != "AXMenuItem" or len(about) > 3):
            yield str(about)


def _said(*command: str) -> str:
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        return done.stdout.decode("utf-8", "replace").strip() or f"nothing, ended with {done.returncode}"
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)


def _exe(pid: int) -> str:
    try:
        return f"{pid} {psutil.Process(pid).exe()}" if pid else "nobody"
    except psutil.Error as error:
        return f"{pid} ({type(error).__name__})"


def _can_list(folder: Path) -> str:
    try:
        return f"{len(os.listdir(folder))} in it, may write: {os.access(folder, os.W_OK)}"
    except OSError as error:
        return str(error)


def _can_read(path: Path) -> str:
    try:
        return repr(path.read_bytes()[:3000].decode("utf-8", "replace"))
    except OSError as error:
        return str(error)

