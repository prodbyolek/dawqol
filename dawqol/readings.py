"""What the Cleaner read in somebody's files, kept for the next search: their fingerprints, whether they're whole, and which samples
the projects name. What didn't change isn't read again then, which saves half an hour on a hard disk with many samples.

It's only there for that. Before a file goes, cleaner.py reads it again.
"""

from __future__ import annotations

import gzip
import json
import logging
import sys
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

log = logging.getLogger(__name__)

READS = 1  # one higher whenever files are looked at in another way: what was read before counts no more then. A test watches over that


def same(value: Any) -> Any:
    return value


# kind -> how JSON gets it, and how it was
FORMS: Dict[str, Tuple[Callable, Callable]] = {
    "glance": (bytes.hex, bytes.fromhex), "digest": (bytes.hex, bytes.fromhex), "uses": (list, lambda names: frozenset(map(sys.intern, names))), "song": (same, bool), "checksum": (same, int),
    "check": (same, lambda found: (found[0] and (str(found[0][0]), str(found[0][1])), int(found[1])))}


def load(path: Path) -> dict:
    """Nothing when there's anything wrong with it: then all files are read once more."""
    found = {}
    try:
        with gzip.open(path, "rt", encoding="ascii") as file:
            if json.loads(next(file)) != READS:
                return {}
            for line in file:
                what, place, size, written, value = json.loads(line)
                found[what, place, size, written] = FORMS[what][1](value)
    except FileNotFoundError:
        pass
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, StopIteration, zlib.error) as error:
        log.warning("What was read before can't be used (%s)", type(error).__name__)
        return {}
    return found


def save(path: Path, found: dict) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(temporary, "wt", compresslevel=1, encoding="ascii", newline="\n") as file:
            file.write(json.dumps(READS) + "\n")
            for (what, place, size, written), value in found.items():
                file.write(json.dumps([what, place, size, written, FORMS[what][0](value)]) + "\n")
        temporary.replace(path)
    except OSError as error:  # the drive is full, say
        log.warning("Couldn't keep what was read (%s)", error)
        forget(temporary)  # not even that may work right now: a virus scanner can have it open


def forget(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
