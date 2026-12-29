"""Audio Monitor's part in the loader: when its meters run, what they're told, and what dawqol.com hears about them.

The meters are another dawqol (monitor_app.py), the child: it hears, measures and draws. So whatever happens in there, the Discord status
and the other tools go on, and Windows lets the DAW go first. The two talk through a pipe (monitor_wire.py).

A host belongs to Qt's thread. What other threads may call only leaves word there."""

from __future__ import annotations

import functools
import getpass
import json
import logging
import math
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .backends import Window
from .config import SITE, data_dir
from .daws import RunningDaw, find_daws
from .folders import write_json
from .monitor_hear import NAMES
from .monitor_layout import merged, screens
from .meters import value
from .monitor_exports import Exports, measure as measure_file
from .monitor_recents import ASKED, Recents
from .monitor_slots import wanted as listens_to
from .monitor_wire import Broken, Reader, pack
from .system import MAC

if not MAC:
    from .backends.monitor_windows import exists, release

log = logging.getLogger(__name__)

EACH = 200  # ms between two looks, while a child runs or something waits
FADES = 1.0  # s: by then a child that has to go is gone
LAST_WORDS = 50  # ms that _end() waits for what a child that's going still says
STARTS = 30.0  # s: by then it's ready
AGAIN = (1, 5, 30)  # s before the next one starts, after the first crash, the second, and each one later
ENOUGH, WITHIN = 3, 300.0  # so many crashes in so many seconds, and it gives up
PAUSE = 300.0  # s without a sound: then an update may close the meters
AFTER_DAW = 300.0  # s after FL Studio or Live closed that a new song in the File manager's folders may still be its export
TRIES = 5  # how often the server gets a drag that it doesn't take
LINE = 4096  # bytes of a line from the child at most. Contract L's are about 1 KB
EXPORT_LINE = 16_384  # bytes of a line from the Export check at most: its file's place and name can be long
PRESSES = ("show", "ghost", "freeze")  # what Audio Monitor's own shortcuts do in the meters: api/monitoring.py's SHORTCUTS


def start_child(pipe: str) -> subprocess.Popen:
    """It's a part of this program: a packed one uses the folder that this one was unpacked into, so it must not start afresh."""
    packed = getattr(sys, "frozen", False)
    around = {name: value for name, value in os.environ.items() if name != "PYINSTALLER_RESET_ENVIRONMENT"}
    return subprocess.Popen(
        [sys.executable, *([] if packed else ["-m", "dawqol"]), "--monitor", pipe], cwd=None if packed else str(Path(__file__).resolve().parent.parent),
        env=around, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)


def is_block(what) -> bool:
    """What the server says about somebody: their settings, and where the windows are on this computer."""
    def is_part(part, name: str) -> bool:
        return isinstance(part, dict) and type(part.get("version")) is int and isinstance(part.get(name), dict)

    return is_part(what, "data") and is_part(what.get("place"), "data")


class _Door(QLocalServer):
    """Lets one in. The socket is made here: PySide finds one that Qt has made (nextPendingConnection) by its address, and now and then
    it still knows an older one there, so a child looked dead that had just come in."""

    def __init__(self, parent: QObject, opened: Callable[[QLocalSocket], None]):
        super().__init__(parent)
        self.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._opened, self._used = opened, False

    def incomingConnection(self, handle: int) -> None:
        socket = QLocalSocket(self)
        socket.setSocketDescriptor(handle)
        if self._used:
            return socket.abort()
        self._used = True
        QTimer.singleShot(0, self.close)  # not right here: Qt still looks who else is there
        self._opened(socket)


class _Child:
    def __init__(self, process, door: _Door, began: float):
        self.process, self.door, self.began = process, door, began
        self.socket: Optional[QLocalSocket] = None
        self.reader = Reader()
        self.ready = False
        self.asked = False  # to go
        self.until: Optional[float] = None  # by when it has to be gone
        self.bar = 0  # its window that has a strip of the screen
        self.said: dict = {}  # about hearing
        self.knows: Optional[dict] = None  # what it was told
        self.pulls = 0  # how often somebody has pulled at its windows, as far as it said so
        self.now: Optional[dict] = None  # the playback that runs, as far as it has said
        self.project = ""  # its DAW's project, for a line that comes after the DAW is gone


def _careful(work):
    """Whatever goes wrong in here, the loader goes on: this is the tray's thread too."""
    @functools.wraps(work)
    def does(self, *arguments):
        try:
            work(self, *arguments)
            self._failing.discard(work.__name__)
        except Exception:
            if work.__name__ not in self._failing:  # not five times a second
                log.exception("Audio Monitor's %s went wrong", work.__name__)
            self._failing.add(work.__name__)
    return does


class MonitorHost(QObject):
    _offered, _ordered, _seen, _rested, _person, _exported = Signal(object), Signal(object), Signal(object), Signal(bool), Signal(str), Signal(object)
    _hung_up, _moved = Signal(), Signal()

    def __init__(self, child: Callable = start_child, path: Optional[Path] = None, clock: Callable[[], float] = time.monotonic, plugin=None,
                 measure: Callable = measure_file, ffmpeg: Callable[[], Optional[Path]] = lambda: None):
        """plugin: what puts dawqol's own into DAWs (monitor_plugin.py), where there is one. measure and ffmpeg: the Export check's
        (monitor_exports.py), ffmpeg the Downloader's where it has one."""
        super().__init__()
        self.on_change: Callable[[], None] = lambda: None
        self.tell: Callable[[dict], None] = lambda message: None
        self.hurry: Callable[[dict], None] = lambda message: None  # an answer that a page waits for
        self.on_shortcuts: Callable[[Dict[str, str]], None] = lambda shortcuts: None  # Audio Monitor's keys changed: shortcuts()
        self.on_checked: Callable[[], None] = lambda: None  # the Export check measured a file: checked() has its numbers now
        self._start_child, self._path, self._clock = child, path or data_dir() / "monitor.json", clock
        self._recents = Recents(self._path.with_name("monitor-recents.json"))
        self._named = False  # whether Recents may say a project's name: the Discord switch "Show the project's name"
        self._exports = Exports(measure, ffmpeg, self._exported.emit, self._checks)
        self._keys: Dict[str, str] = {}  # what on_shortcuts said last
        self._failing: set = set()
        self._resting, self._stopped = True, False
        self._block: Optional[dict] = None
        self._drag: Optional[dict] = None  # where somebody pulled the windows, until the server has it
        self._daw: Optional[RunningDaw] = None
        self._open: set = set()  # the DAWs' process ids
        self._daws_seen = -math.inf  # when a DAW was open last, as far as on_windows said
        self._child: Optional[_Child] = None
        self._falls: List[float] = []
        self._broken, self._next = False, -math.inf
        self._heard = -math.inf  # when there was sound the last time, unless there is some now
        self._plugin, self._its_rest, self._sought = plugin, True, (None, "")  # and what that one was told
        self._screens = screens(QGuiApplication.instance())
        self._overview = self._look_around()
        self._timer = QTimer(self, interval=EACH)
        self._timer.timeout.connect(self.tick)
        queued = Qt.ConnectionType.QueuedConnection
        self._offered.connect(self._take, queued)
        self._ordered.connect(self._pass_on, queued)
        self._seen.connect(self._see, queued)
        self._rested.connect(self._rest, queued)
        self._person.connect(self._use, queued)
        self._hung_up.connect(self.tick, queued)
        self._moved.connect(self._report, queued)
        self._exported.connect(self._export, queued)
        if plugin:
            plugin.on_change = self._moved.emit

    # From any thread

    def offer(self, block: Optional[dict]) -> None:
        """What the server has. None: it's not for this person."""
        self._offered.emit(block)

    def command(self, message: dict) -> None:
        self._ordered.emit(message)

    def on_windows(self, windows: List[Window]) -> None:
        if not MAC:
            self._seen.emit(find_daws(windows))

    def rest(self, resting: bool) -> None:
        """Logged out, so nothing stays here. It begins that way."""
        self._rested.emit(resting)

    def configure(self, config) -> None:
        """The loader's settings, or None. Here only whether a project may be named counts."""
        self._named = bool(config and config.show_project_name)

    def use(self, person) -> None:
        """Whose Recents these are: the account's number in dawqol.com's welcome."""
        self._person.emit(str(person) if type(person) is int else "")

    def rendered(self, render: dict) -> None:
        """A new render in the File manager's folders (Folders.on_render): the Export check measures it, where it's on."""
        self._exports.offer(render)

    def checked(self, location: int, place: str, size: Any = None, when: Any = None) -> Optional[dict]:
        """What the Export check found in a render that the File manager shows: {"integrated", "max_true_peak", "lra", "lights"}, or None.
        With size and when, only while they're the measured file's."""
        return self._exports.checked(location, place, size, when)

    def overview(self) -> dict:
        return self._overview

    def shortcuts(self) -> Dict[str, str]:
        """Audio Monitor's own keys, {"show": "Ctrl+Alt+KeyM", ...} as dawqol/shortcuts.py writes them, while it's on for this person. None
        otherwise. The loader's keys keep them from FL Studio and Live."""
        if not self._on():
            return {}
        given = self._block["data"].get("shortcuts")
        given = given if isinstance(given, dict) else {}
        return {name: given[name] for name in PRESSES if isinstance(given.get(name), str) and given[name]}

    @property
    def busy(self) -> bool:
        """Whether an update would take the meters away from somebody who's making music, or come between while the plugin is copied."""
        child = self._child
        return bool(self._plugin and self._plugin.working) or child is not None and (child.said.get("state") == "hearing" or self._clock() - self._heard < PAUSE)

    # Qt's thread

    def start(self) -> None:
        self._stopped = False
        self._ask_plugin("start")
        self.tick()

    @_careful
    def stop(self) -> None:
        """Afterwards the child is gone: a packed loader deletes the folder that both run from."""
        self._stopped = True
        self._timer.stop()
        self._ask_plugin("stop")
        self._exports.stop()
        if self._child:
            self._send_away()
        child = self._child  # one that hasn't said hello is gone already
        if child:
            if child.socket.bytesToWrite():
                child.socket.waitForBytesWritten(200)
            try:
                child.process.wait(FADES)
            except subprocess.TimeoutExpired:
                pass
            self._end()

    @_careful
    def tick(self) -> None:
        """Everything that takes time or that the child does by itself. Once too often does no harm."""
        now, child = self._clock(), self._child
        if child:
            code, late = child.process.poll(), child.until is None and not child.ready and now - child.began >= STARTS
            if code is not None or late or child.until is not None and now >= child.until:
                self._end()
                if not child.asked:
                    self._fell(f"ended by themselves ({code})" if code is not None else f"weren't ready after {STARTS:.0f} seconds" if late else "hung up")
            elif child.until is None and child.socket and child.socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                child.until = now + FADES  # it's ending
        child, wanted = self._child, not (MAC or self._stopped or self._broken) and self._on() and self._daw is not None
        if child and child.until is None:
            self._inform() if wanted else self._send_away()
        elif wanted and not child and now >= self._next:
            self._begin()
        if self._child or wanted:
            self._timer.isActive() or self._timer.start()
        else:
            self._timer.stop()
        self._tell_plugin()
        self._report()

    def _on(self) -> bool:
        return not self._resting and self._block is not None and self._block["data"].get("on") is True

    # Which DAW

    @_careful
    def _see(self, daws: List[RunningDaw]) -> None:
        daws, before = [daw for daw in daws if daw.main and daw.main.handle], self._daw
        in_front = [daw for daw in daws if any(window.focused for window in (daw.main, *daw.windows))]
        if before and before.pid not in [daw.pid for daw in daws] and exists(before.main.handle, before.pid):
            daws.append(before)  # it's only out of sight
        if {daw.pid for daw in daws} - self._open:
            self._forgive()
        if daws or self._open:
            self._daws_seen = self._clock()
        self._open = {daw.pid for daw in daws}
        self._daw = next(iter(in_front + [daw for daw in daws if before and daw.pid == before.pid] + daws), None)
        self._screens = screens(QGuiApplication.instance())
        self.tick()

    # What's set

    @_careful
    def _rest(self, resting: bool) -> None:
        if resting == self._resting:
            return
        self._resting, self._block, self._drag = resting, None, None
        if resting:
            for path in (self._path, self._path.with_suffix(".tmp")):
                path.unlink(missing_ok=True)
            self._belongs("")  # they stay for that person, but nobody sees them
        else:
            self._remember()
        self._say_keys()
        self.tick()

    def _say_keys(self) -> None:
        """on_shortcuts, when Audio Monitor's keys are others now."""
        now = self.shortcuts()
        if now != self._keys:
            self._keys = now
            self.on_shortcuts(dict(now))

    @_careful
    def _take(self, offered: Optional[dict]) -> None:
        if self._resting or offered is not None and not is_block(offered):
            return
        was_on, self._block = self._on(), offered
        if self._drag:
            self._send_drag(offered)
        if self._on() and not was_on:
            self._forgive()
        self._save()
        self._say_keys()
        self.tick()

    @_careful
    def _use(self, person: str) -> None:
        self._belongs(person)

    def _belongs(self, person: str) -> None:
        """Whose Recents are seen and kept, and so whose checked renders the File manager's rows show."""
        if person != self._recents.person:
            self._recents.use(person)
            self._exports.know(self._recents.exports())

    def _checks(self) -> bool:
        """Whether the Export check measures now: somebody's logged in whose Recents they are, Audio Monitor is on for them and "Check my
        exports" is, the measuring library is there (Windows' only), and FL Studio or Live is open or was AFTER_DAW ago: what comes into the
        folders otherwise was downloaded or copied. From any thread: what it reads is replaced, never changed."""
        block = self._block
        if MAC or self._resting or not self._recents.person or block is None or block["data"].get("on") is not True:
            return False
        if not self._open and self._clock() - self._daws_seen >= AFTER_DAW:
            return False
        settings = block["data"].get("settings")
        return value(settings if isinstance(settings, dict) else {}, "readouts.export_check") == 1

    @_careful
    def _export(self, line: dict) -> None:
        """A line from the Export check, for Recents. Not when it was measured for somebody else, or that file was rendered again since."""
        file = line["file"]
        if self._exports.checked(file["location"], file["place"], file["bytes"], file["when"]) is None:
            return
        self.on_checked()
        if len(json.dumps(line)) > EXPORT_LINE:
            log.warning("The Export check's line is too long for Recents")
            return
        self._recents.add(line)

    @_careful
    def _pass_on(self, message: dict) -> None:
        child = self._child
        if message.get("do") == "try" and isinstance(message.get("data"), dict) and child and child.ready and child.until is None:
            self._say({"do": "try", "data": message["data"]})
        elif message.get("do") == "plugin" and message.get("what") in ("add", "remove") and self._block:
            self._ask_plugin("order", message["what"])
        elif message.get("do") == "key" and message.get("what") in PRESSES and child and child.ready and child.until is None:
            self._say({"do": "key", "what": message["what"]})
        elif message.get("do") == "recents" and type(message.get("ask")) is int:
            self.hurry(self.recents(message["ask"], *(value if type(value) is int and value > 0 else 0 for value in (message.get("since"), message.get("before")))))

    def recents(self, ask: int, since: int, before: int) -> dict:
        """The page's question, answered: the newest lines after `since`, or the ones before `before`, and the playback that runs now."""
        lines, more = self._recents.read(since, before, ASKED)
        child = self._child
        return {"type": "monitor", "do": "recents", "ask": ask, "lines": lines, "now": child.now if child else None, "more": more}

    def _place(self) -> dict:
        return self._drag["place"] if self._drag else self._block["place"]["data"]

    def _remember(self) -> None:
        """What was there the last time, for a start without the internet."""
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            log.warning("Audio Monitor's settings can't be read (%s)", error)
            return
        if isinstance(saved, dict) and is_block(saved.get("block")):
            self._block, drag = saved["block"], saved.get("drag")
            if isinstance(drag, dict) and type(drag.get("version")) is int and all(isinstance(drag.get(name), dict) for name in ("was", "place", "sent")):
                self._drag = {**{name: drag[name] for name in ("version", "was", "place", "sent")}, "tries": 0}

    def _save(self) -> None:
        try:
            write_json(self._path, {"block": self._block, "drag": self._drag})
        except OSError as error:
            log.warning("Audio Monitor's settings can't be saved (%s)", error)

    # Where somebody pulled the windows

    def _drop(self, was, place) -> None:
        """Where the child's windows were, and where they are now that somebody has let go. Something newer from dawqol.com may still be
        on its way to it, so only what was pulled goes on top of that."""
        child = self._child
        child.pulls += 1
        if not isinstance(was, dict) or not isinstance(place, dict) or not self._block:
            return
        newest = merged(was, place, self._place())
        child.knows["place"] = place
        if self._drag:  # one is on its way to the server already. This one goes when that has arrived
            self._drag["place"] = newest
        else:
            theirs = self._block["place"]
            self._drag = {"version": theirs["version"], "was": theirs["data"], "place": newest, "sent": newest, "tries": 1}
            self._tell_server()
        self._save()

    def _send_drag(self, offered: Optional[dict]) -> None:
        """The server has said what it knows, which may be from before the drag."""
        drag, theirs = self._drag, offered and offered["place"]
        if theirs and theirs["version"] != drag["version"]:
            if theirs["data"] == drag["sent"]:
                drag["tries"] = 0  # it has arrived
            else:  # somebody was faster on dawqol.com
                drag["place"] = merged(drag["was"], drag["place"], theirs["data"])
        if not theirs or theirs["data"] == drag["place"] or drag["tries"] >= TRIES:
            self._drag = None  # it has it, or it doesn't want it
            return
        drag.update(version=theirs["version"], was=theirs["data"], sent=drag["place"], tries=drag["tries"] + 1)
        self._tell_server()

    def _tell_server(self) -> None:
        try:
            self.tell({"type": "monitor", "do": "place", "version": self._drag["version"], "place": self._drag["place"]})
        except Exception:
            log.exception("Nobody took where the meters are now")

    # The plugin

    def _tell_plugin(self) -> None:
        """Whether somebody is there who has the tool, on or off, and whose copies the page shows."""
        if self._stopped:
            return
        resting, daw = self._block is None, self._daw
        if resting != self._its_rest:
            self._its_rest = resting
            self._ask_plugin("rest", resting)
        sought = ((daw.spec.key, daw.pid), "" if resting else listens_to(self._place(), daw.spec.key)[1]) if daw else (None, "")
        if sought != self._sought:
            self._sought = sought
            self._ask_plugin("look_for", *sought)

    def _ask_plugin(self, what: str, *given):
        """Whatever goes wrong in there, the meters go on."""
        if not self._plugin:
            return None
        failing = f"plugin.{what}"
        try:
            answer = getattr(self._plugin, what)(*given)
            self._failing.discard(failing)
            return answer
        except Exception:
            if failing not in self._failing:
                log.exception("The plugin's %s went wrong", what)
            self._failing.add(failing)
            return None

    # The child

    def _begin(self) -> None:
        door = _Door(self, self._welcome)
        name = f"dawqol-monitor-{getpass.getuser()}-{secrets.token_hex(8)}"
        try:
            if not door.listen(name):
                raise OSError(door.errorString())
            self._child = _Child(self._start_child(name), door, self._clock())
        except OSError as error:
            door.deleteLater()
            self._fell(f"couldn't be started ({error})")

    @_careful
    def _welcome(self, socket: QLocalSocket) -> None:
        self._child.socket = socket
        socket.readyRead.connect(self._listen)
        socket.disconnected.connect(self._hung_up)
        self.tick()

    def _inform(self) -> None:
        """Tells the child what it doesn't know yet."""
        child, daw = self._child, self._daw
        child.project = daw.project
        if not child.socket:
            return
        now = {"version": self._block["version"], "data": self._block["data"], "place": self._place(),
               "daw": {"key": daw.spec.key, "pid": daw.pid, "exe": daw.exe, "version": daw.version, "window": daw.main.handle}}
        if isinstance(self._block.get("platforms"), list):  # the streaming check's table, from a dawqol.com since P3
            now["platforms"] = self._block["platforms"]
        before, child.knows = child.knows, now
        if before is None:
            return self._say({"do": "start", "site": SITE, **now})
        if now["daw"] != before["daw"]:
            self._say({"do": "daw", "daw": now["daw"]})
        if (now["data"], now["place"], now.get("platforms")) != (before["data"], before["place"], before.get("platforms")):
            table = {"platforms": now["platforms"]} if "platforms" in now else {}
            self._say({"do": "data", "version": now["version"], "data": now["data"], "place": now["place"], **table, "heard": child.pulls})

    def _say(self, message: dict) -> None:
        if self._child.socket.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self._child.socket.write(pack(message))
            self._child.socket.flush()

    @_careful
    def _listen(self) -> None:
        child = self._child
        if not child or not child.socket:
            return
        self._read(child)
        self.tick()

    def _read(self, child: _Child) -> None:
        """What the child has said, as far as it has come."""
        try:
            for message in child.reader.feed(bytes(child.socket.readAll().data())):
                self._hear(child, message)
        except Broken as error:
            log.warning("Audio Monitor's meters talk nonsense (%s)", error)
            child.until = self._clock()

    def _hear(self, child: _Child, message: dict) -> None:
        kind = message.get("is")
        if kind == "ready":
            child.ready = True
        elif kind == "appbar" and type(message.get("window")) is int:
            child.bar = message["window"]
        elif kind == "hearing" and all(isinstance(message.get(name), str) for name in ("state", "by", "sentence", "fix")):
            if child.said.get("state") == "hearing":
                self._heard = self._clock()
            child.said = {**{name: message[name] for name in ("state", "by", "sentence", "fix")}, "output": message["output"] if isinstance(message.get("output"), str) else ""}
        elif kind == "place" and child.knows and child is self._child:  # one that's going (_end() reads its last words) takes its place with it
            self._drop(message.get("was"), message.get("place"))
        elif kind == "playing":
            child.now = self._line(child, message.get("line"))
        elif kind == "played":
            line = self._line(child, message.get("line"))
            if line:
                self._recents.add(line)

    def _line(self, child: _Child, given) -> Optional[dict]:
        """A line from the child, with the DAW that it heard and its project's name, where that may be said."""
        if given is None:
            return None
        if not isinstance(given, dict) or given.get("kind") != "play" or len(json.dumps(given)) > LINE:  # exports are the loader's own
            log.warning("Audio Monitor's meters sent something that's no line")
            return None
        heard, daw = (child.knows or {}).get("daw") or {}, self._daw
        project = (daw.project if daw and daw.pid == heard.get("pid") else child.project if daw is None else "") if self._named else ""
        return {**given, "daw": heard.get("key", ""), "project": project}

    def _send_away(self) -> None:
        child = self._child
        child.asked = True
        if child.until is None:
            child.until = self._clock() + (FADES if child.socket else 0)
        if child.socket:
            self._say({"do": "quit"})
        else:
            self._end()  # it hasn't even said hello

    def _end(self) -> None:
        """It's gone, or it goes now, and what it had is free again."""
        child, self._child = self._child, None
        if child.socket:  # its last line, before abort() throws it away. A child that has hung up may still have some in the buffer
            if not child.socket.bytesAvailable() and child.socket.state() == QLocalSocket.LocalSocketState.ConnectedState:
                child.socket.waitForReadyRead(LAST_WORDS)
            self._read(child)
        if child.process.poll() is None:
            child.process.terminate()
            try:
                child.process.wait(1)
            except subprocess.TimeoutExpired:
                log.warning("Audio Monitor's meters don't end")
        if child.said.get("state") == "hearing":
            self._heard = self._clock()
        if child.socket:
            child.socket.abort()
        child.door.close()
        child.door.deleteLater()  # and with it the socket
        if child.bar:
            release(child.bar)

    def _fell(self, how: str) -> None:
        now = self._clock()
        self._falls.append(now)
        self._broken = sum(now - fall < WITHIN for fall in self._falls) >= ENOUGH
        self._next = now + AGAIN[min(len(self._falls), len(AGAIN)) - 1]
        log.warning("Audio Monitor's meters %s%s", how, ". They stay closed until a DAW opens" if self._broken else "")

    def _forgive(self) -> None:
        self._falls, self._broken, self._next = [], False, -math.inf

    # What dawqol.com hears

    def _look_around(self) -> dict:
        daw, child = self._daw.spec.key if self._daw else "", self._child
        said = {"by": "", "fix": "", "output": ""}
        if MAC:
            said.update(state="mac", sentence="Audio Monitor isn't ready for Macs yet")
        elif not self._on():
            said.update(state="off", sentence="")
        elif self._broken:
            said.update(state="broken", sentence="The meters stopped three times. They try again when you open your DAW the next time.")
        elif not daw:
            said.update(state="waiting", sentence="Opens with FL Studio or Live")
        elif child and child.said and child.until is None:
            said = child.said
        else:
            said.update(state="starting", sentence=f"Listening for {NAMES[daw]}")
        return {**said, "daw": daw, "running": child is not None, "version": self._block["version"] if self._block else 0, "screens": [
            {"id": screen.id, "name": screen.name, "x": screen.x, "y": screen.y, "width": screen.width, "height": screen.height, "main": screen.main}
            for screen in self._screens if self._block],  # they're nobody's business when the tool isn't for this person
            "plugin": self._ask_plugin("overview") if self._block else None, "recents": bool(self._block)}  # the page may ask for them (0.14.0)

    def _report(self) -> None:
        overview = self._look_around()
        if overview == self._overview:
            return
        self._overview = overview
        try:
            self.on_change()
        except Exception:
            log.exception("Nobody took what Audio Monitor does")
