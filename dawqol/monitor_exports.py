"""The Export check: each new render in the File manager's folders (dawqol/folders.py tells them) is measured once, the whole file at
a time, while Audio Monitor is on for this person and its "Export check" is. What comes out is a line in Recents (contract L, kind
"export"), and the File manager's row of that file shows its loudness and lights while the file is the same. A file shorter than a
playback that leaves a line (SHORTEST) is a sample or a loop, and leaves none. What counts as a new render is folders.py's to say, and the
host's whether it's time: only while FL Studio or Live is open, or was a moment ago.

It measures in a program of its own ("dawqol --measure", the same program, below normal and without a window), one file at a time on a
thread of its own: whatever goes wrong with a file stays out of the loader. WAV, AIFF, FLAC and MP3 are read as they are; the others only
with the Downloader's ffmpeg, which makes a WAV of them in the system's temporary folder first."""

from __future__ import annotations

import json
import logging
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from .lengths import length_of
from .monitor_readouts import SHORTEST

log = logging.getLogger(__name__)

READS = {"wav", "aif", "aiff", "flac", "mp3"}
CONVERTS = {"ogg", "oga", "opus", "m4a", "aac", "wma"}  # only with the Downloader's ffmpeg
LONGEST = 300  # s for one file at most
ROOM = 1 << 30  # bytes that have to be free in the temporary folder for a WAV made by ffmpeg
NUMBERS = ("integrated", "max_shortterm", "lra", "max_true_peak", "plr", "clips", "clip_peak", "lights", "bass_loss", "dc")
CHECKED = ("integrated", "max_true_peak", "lra", "lights")  # what the File manager's row shows
QUIET = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
COPY = "dawqol-export-check-"  # how the WAVs that ffmpeg makes begin
ENDING = 2  # s that stop() waits for the file that's being measured to be done with
Started = Callable[[subprocess.Popen], None]


def _run(command: list, started: Started, out: Any = subprocess.DEVNULL, **more) -> Tuple[Optional[int], bytes]:
    """A program, LONGEST seconds at most: (its exit code or None, what it said)."""
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL, creationflags=QUIET, **more)
    except OSError as error:
        log.warning("The Export check can't start %s (%s)", Path(command[0]).name, error)
        return None, b""
    started(process)
    try:
        said, _ = process.communicate(timeout=LONGEST)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        log.warning("The Export check gave up on a file after %s s", LONGEST)
        return None, b""
    return process.returncode, said or b""


def measure(path: Path, started: Started = lambda process: None) -> Optional[dict]:
    """Contract L's numbers of a whole file (dawqol/monitor_readouts.py's file_line), from "dawqol --measure", started like the meters
    (monitor_host.start_child). None when it can't be measured."""
    packed = getattr(sys, "frozen", False)
    around = {name: value for name, value in os.environ.items() if name != "PYINSTALLER_RESET_ENVIRONMENT"}  # a packed one uses this one's folder
    code, said = _run([sys.executable, *([] if packed else ["-m", "dawqol"]), "--measure", str(path)], started, subprocess.PIPE,
                      cwd=None if packed else str(Path(__file__).resolve().parent.parent), env=around)
    try:
        found = json.loads(said.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return found if code == 0 and isinstance(found, dict) else None


def measured(path: str) -> Tuple[dict, int]:
    """What "dawqol --measure PATH" prints as its one line, and its exit code: the file's line (monitor_readouts.file_line) and 0, or
    {"error": ...} and 1."""
    from . import dqm  # only here: the loader itself doesn't load the measuring library for this
    from .monitor_readouts import file_line
    try:
        numbers = dqm.measure(Path(path))
        return json.loads(json.dumps(file_line(numbers), allow_nan=False)), 0
    except (dqm.Missing, OSError, ValueError) as error:
        return {"error": str(error)}, 1


def _number(value: Any, whole: bool = False) -> bool:
    return value is None and not whole or isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _cleaned(found: Any) -> Optional[dict]:
    """What came out of a measurement, as a line has it, or None for anything else."""
    if not isinstance(found, dict) or "error" in found or not _number(found.get("seconds"), True) or not isinstance(found.get("where"), dict):
        return None
    if not all(_number(found.get(name)) for name in NUMBERS):
        return None
    return {"kind": "export", "seconds": found["seconds"], **{name: found.get(name) for name in NUMBERS}, "where": found["where"]}


class Exports:
    def __init__(self, measure: Callable[..., Optional[dict]] = measure, ffmpeg: Callable[[], Optional[Path]] = lambda: None,
                 on_result: Callable[[dict], None] = lambda line: None, allowed: Callable[[], bool] = lambda: False, temporary: Optional[Path] = None) -> None:
        """on_result gets each line on this one's own thread. allowed(): whether Audio Monitor and the Export check are on now. temporary:
        where ffmpeg's WAVs go, the system's temporary folder unless it's given."""
        self._measure, self._ffmpeg, self._on_result, self._allowed = measure, ffmpeg, on_result, allowed
        self._temporary = temporary
        self._files: "queue.Queue[Tuple[int, dict]]" = queue.Queue()
        self._lock = threading.Lock()
        self._calm = threading.Condition(self._lock)
        self._waiting = 0  # files offered and not looked at yet
        self._known: Dict[Tuple[int, str], Tuple[Any, Any, dict]] = {}  # (location, place) -> (bytes, when, what the row shows)
        self._era = 0  # one more with each know(): what was offered before counts for nothing
        self._running: Optional[subprocess.Popen] = None
        self._stopped = False
        self._thread: Optional[threading.Thread] = None

    def offer(self, render: dict) -> None:
        """A new render, from any thread: {"location", "place", "path", "bytes", "when"}. What was known of an earlier file there is
        forgotten in any case."""
        key = (render.get("location"), render.get("place"))
        ending = Path(str(render.get("path", ""))).suffix[1:].lower()
        with self._lock:
            known = self._known.get(key)
            if known and known[:2] != (render.get("bytes"), render.get("when")):
                del self._known[key]
            if self._stopped or ending not in READS | CONVERTS or not self._allowed():
                return
            self._waiting += 1
            if not self._thread:
                self._thread = threading.Thread(target=self._work, name="dawqol-export-check", daemon=True)
                self._thread.start()
            era = self._era
        self._files.put((era, render))

    def checked(self, location: int, place: str, size: Any = None, when: Any = None) -> Optional[dict]:
        """What the File manager's row of this file shows: {"integrated", "max_true_peak", "lra", "lights"}, or None. With size and
        when, only while they're the measured file's."""
        with self._lock:
            known = self._known.get((location, place))
        if not known or size is not None and (size, when) != known[:2]:
            return None
        return dict(known[2])

    def know(self, lines: Iterable[Any]) -> None:
        """What was checked before: Recents' exports, at a start or for another person. What was offered before, also a file that's
        measured now, leaves no line: it was for somebody else."""
        known = {}
        for line in lines:
            file = line.get("file") if isinstance(line, dict) else None
            if isinstance(file, dict) and isinstance(file.get("place"), str):
                known[(file.get("location"), file["place"])] = (file.get("bytes"), file.get("when"), {name: line.get(name) for name in CHECKED})
        with self._lock:
            self._known, self._era = known, self._era + 1

    def idle(self, seconds: Optional[float] = None) -> bool:
        """Waits until each file that was offered has been looked at. False: it took longer."""
        with self._calm:
            return self._calm.wait_for(lambda: not self._waiting, seconds)

    def stop(self) -> None:
        """For good: the loader quits. A program that measures now ends at once, and nothing else is measured. Returns once a WAV that ffmpeg
        made for it is gone, ENDING seconds at most."""
        with self._lock:
            self._stopped, running = True, self._running
        if running and running.poll() is None:
            running.kill()
        self.idle(ENDING)

    # Its own thread

    def _folder(self) -> Path:
        return self._temporary or Path(tempfile.gettempdir())

    def _work(self) -> None:
        for left in self._folder().glob(f"{COPY}*.wav"):  # from a loader that was ended while ffmpeg made one. One that's in use is younger
            try:
                if time.time() - left.stat().st_mtime > 2 * LONGEST:
                    left.unlink()
            except OSError as error:
                log.warning("The Export check can't delete an earlier WAV (%s)", error)
        while True:
            era, render = self._files.get()
            try:
                self._one(era, render)
            except Exception:  # noqa: BLE001  whatever it is, the next file is measured all the same
                log.exception("The Export check failed on a file")
            finally:
                with self._calm:
                    self._waiting -= 1
                    self._running = None
                    self._calm.notify_all()

    def _started(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._running = process
            stopped = self._stopped
        if stopped:
            process.kill()

    def _one(self, era: int, render: dict) -> None:
        if self._stopped or era != self._era or not self._allowed():  # switched off meanwhile, or somebody else is logged in
            return
        path = Path(str(render["path"]))
        if 0 < length_of(str(path)) < SHORTEST:  # what the file says of itself, from a few bytes: a sample or a loop isn't worth a program
            return
        found = _cleaned(self._measure(path, self._started) if path.suffix[1:].lower() in READS else self._converted(path))
        if not found or found["seconds"] < SHORTEST or self._stopped or not self._allowed():  # shorter than a playback that counts: a sample, a loop
            return
        line = {**found, "began": render["when"], "file": {"location": render["location"], "place": render["place"], "name": path.name,
                                                             "bytes": render["bytes"], "when": render["when"]}}
        with self._lock:
            if era != self._era:
                return
            self._known[(render["location"], render["place"])] = (render["bytes"], render["when"], {name: line[name] for name in CHECKED})
        self._on_result(line)

    def _converted(self, path: Path) -> Optional[dict]:
        """A WAV of it by ffmpeg, measured and deleted again. None without ffmpeg, or without a GB free for the WAV."""
        ffmpeg = self._ffmpeg()
        if not ffmpeg:
            return None
        folder = self._folder()
        try:
            if shutil.disk_usage(folder).free < ROOM:
                return None
            handle, name = tempfile.mkstemp(".wav", COPY, folder)
            os.close(handle)
        except OSError as error:
            log.warning("The Export check has no room for a WAV (%s)", error)
            return None
        copy = Path(name)
        try:
            code, _ = _run([str(ffmpeg), "-hide_banner", "-nostdin", "-y", "-i", str(path), "-map", "0:a:0", "-c:a", "pcm_f32le", "-f", "wav", str(copy)], self._started)
            return self._measure(copy, self._started) if code == 0 and not self._stopped else None
        finally:
            try:
                copy.unlink(missing_ok=True)
            except OSError as error:
                log.warning("The Export check's WAV can't be deleted (%s)", error)
