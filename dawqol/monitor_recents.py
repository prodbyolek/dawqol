"""Recents: the lines that playbacks and exports leave (contract L), kept on this computer only, and only for the person who's logged in
here: another dawqol account on this computer starts with none, as with the File manager's folders.

The host (monitor_host.py) is the only one that writes them, on Qt's thread. The page reads them through dawqol.com while it's open, and
the server keeps none of them."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .config import data_dir
from .folders import MOST_BYTES, fitting, write_json

log = logging.getLogger(__name__)

MOST = 500  # lines that stay
ASKED = 100  # lines in one answer at most


class Recents:
    def __init__(self, path: Optional[Path] = None, clock: Callable[[], float] = time.time) -> None:
        self._path, self._clock = path or data_dir() / "monitor-recents.json", clock
        self._person = ""
        self._lines: List[dict] = []  # oldest first

    @property
    def person(self) -> str:
        """Whose they are now: "" while nobody is logged in."""
        return self._person

    def use(self, person: str) -> None:
        """Whose they are: a dawqol account's number, or "" while nobody is logged in, when nothing shows and nothing is kept. Another
        person's lines are deleted at once."""
        if person == self._person:
            return
        self._person, self._lines = person, []
        if not person:
            return
        kept = self._load()
        if kept and kept[0] == person:
            self._lines = kept[1]
        elif kept:
            for path in (self._path, self._path.with_suffix(".tmp")):
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    log.warning("Audio Monitor's Recents of somebody else can't be deleted (%s)", error)

    def add(self, line: dict) -> Optional[dict]:
        """Keeps a line, with its "id": ms since 1970, or one more than the last one's when that isn't more. None while nobody is logged in."""
        if not self._person:
            return None
        number = max(int(self._clock() * 1000), max((each["id"] for each in self._lines), default=0) + 1)
        kept = {"id": number, **{key: value for key, value in line.items() if key != "id"}}
        self._lines = [*self._lines, kept][-MOST:]
        try:
            write_json(self._path, {"person": self._person, "lines": self._lines})  # as .tmp first, so the file is never half written
        except OSError as error:
            log.warning("Audio Monitor's Recents can't be saved (%s)", error)
        return kept

    def read(self, since: int = 0, before: int = 0, most: int = ASKED) -> Tuple[List[dict], bool]:
        """Newest first: those after `since` and before `before` (0: either way), at most `most` and only as many as fit into one message,
        and whether older ones are left."""
        found = [line for line in reversed(self._lines) if line["id"] > since and (not before or line["id"] < before)]
        shown = fitting(found[:max(most, 0)], MOST_BYTES)
        return shown, len(shown) < len(found)

    def exports(self) -> List[dict]:
        return [line for line in self._lines if line.get("kind") == "export"]

    def _load(self) -> Optional[Tuple[str, List[dict]]]:
        """Whose the file's lines are, and the good ones of them. None when there's no file or it's damaged."""
        try:
            kept = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            log.warning("Audio Monitor's Recents can't be read (%s)", error)
            return None
        if not isinstance(kept, dict) or not isinstance(kept.get("person"), str) or not isinstance(kept.get("lines"), list):
            log.warning("Audio Monitor's Recents are damaged, so they start over")
            return None
        return kept["person"], [line for line in kept["lines"] if isinstance(line, dict) and type(line.get("id")) is int][-MOST:]
