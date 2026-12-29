"""What the Cleaner moved to the Recycle Bin (on a Mac that's the Trash), so that it can come back. Every cleaning has a file of its
own, and each file that goes is written down there right away: also when the computer goes off in the middle, nothing that's gone
is forgotten.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
from pathlib import Path
from typing import List, NamedTuple

from . import checks, system
from .folders import patiently

log = logging.getLogger(__name__)

NAME = re.compile(r"(\d+)-(\d+)\.txt")  # the account's number, and the cleaning's


class Gone(NamedTuple):
    path: str  # where it was
    there: str  # where it is in the Recycle Bin or the Trash
    size: int
    number: int  # in its cleaning, which stays the same however many of the others came back
    along: bool = False  # Live's notes about a sound went with it, and come back with it. They have its number, and nobody counts them
    drive: int = 0  # its drive's number. Another drive can have the same letter or name by now
    written: int = 0  # st_mtime_ns, only on a Mac: see is_there()

    def is_there(self) -> bool:
        """Whether it's still in the Recycle Bin or the Trash. Windows gives each file in there a name that no other one gets. A Mac's Trash keeps the names,
        so once somebody emptied it another file can be where this one was. An OSError means that the Mac doesn't say."""
        if not system.MAC:
            return os.path.isfile(self.there)
        try:
            seen = os.stat(self.there)
        except OSError as error:
            if error.errno in checks.NOTHING_THERE:
                return False
            raise
        return stat.S_ISREG(seen.st_mode) and seen.st_size == self.size and (not self.written or abs(seen.st_mtime_ns - self.written) < 10 ** 9)  # not every cloud keeps the time as exactly

    def drive_is_there(self) -> bool:
        """Whether the drive with its Recycle Bin is connected, and not another one that's called like it."""
        its_bin = os.path.dirname(self.there)
        if not system.MAC:
            return os.path.isdir(its_bin) and drive_number(its_bin) == self.drive
        if self.drive:  # then its number says it all. The Trash itself can be gone: some programs take it off every stick
            return drive_number(self.there) == self.drive
        return os.path.isdir(os.path.dirname(its_bin))

    def noted(self) -> tuple:
        """What's written down about it. Windows' files stay as they are."""
        return tuple(self) if system.MAC else tuple(self)[:6]


def drive_number(path: str) -> int:
    """What tells the drive that a path is on from all others. A Mac hands out st_dev anew at each start, so there it's the number that a drive
    got when it was made. 0: it's the Mac's own one, or it has no such number."""
    if not system.MAC:
        return os.stat(path).st_dev
    drive = system.drive_of(path)
    return int.from_bytes(checks.told(drive, checks.ITS_DRIVE), "big") if drive != "/" else 0


class Cleaning:
    def __init__(self, path: Path, number: int, when: int, files: List[Gone]):
        self.path, self.id, self.when, self.files = path, number, when, files
        self.unsaved = False  # its file doesn't have all of it, so the Cleaner tries again later

    @property
    def size(self) -> int:
        return sum(each.size for each in self.files)

    @property
    def count(self) -> int:
        return sum(not each.along for each in self.files)

    def add(self, gone: Gone) -> None:
        self.files.append(gone)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="ascii", newline="\n") as file:
                if not file.tell():
                    file.write(json.dumps(self.when) + "\n")
                file.write(("\n" if self.unsaved else "") + json.dumps(gone.noted()) + "\n")  # the last one may be there by half
                file.flush()
                os.fsync(file.fileno())
        except OSError as error:  # the drive is full, say. It's still known until the loader ends, and it's in the Recycle Bin
            log.warning("Couldn't note what was moved to the %s (%s)", system.BIN, error)
            self.unsaved = True

    def keep(self, files: List[Gone]) -> None:
        """Only these are left."""
        self.files, self.unsaved = files, False
        try:
            if not files:
                self.path.unlink()
                return
            temporary = self.path.with_suffix(".tmp")
            with temporary.open("w", encoding="ascii", newline="\n") as file:
                file.writelines(json.dumps(each) + "\n" for each in (self.when, *(gone.noted() for gone in files)))
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path)
        except FileNotFoundError:
            pass
        except OSError as error:
            log.warning("Couldn't note what's left in the %s (%s)", system.BIN, error)
            self.unsaved = True


def load(folder: Path, person: str) -> List[Cleaning]:
    """A person's cleanings, the oldest first."""
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        match = NAME.fullmatch(name)
        if match and match.group(1) == person:
            cleaning = read(folder / name, int(match.group(2)))
            if cleaning.files:
                found.append(cleaning)
    return sorted(found, key=lambda each: each.id)


def read(path: Path, number: int) -> Cleaning:
    when, files = int(time.time()), []
    try:
        lines = patiently(path.read_text, "ascii", "replace").splitlines()
    except OSError as error:
        log.warning("A cleaning can't be read (%s)", error)
        lines = []
    for line in lines:
        try:
            each = json.loads(line)
            if isinstance(each, list):
                files.append(Gone(str(each[0]), str(each[1]), int(each[2]), int(each[3]), each[4] is True, int(each[5]), int(each[6]) if len(each) > 6 else 0))
            else:
                when = int(each)
        except (ValueError, TypeError, IndexError):
            continue  # the last line, when the computer went off while it was written
    return Cleaning(path, number, when, files)
