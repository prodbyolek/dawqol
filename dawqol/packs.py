"""ZIPs that are unpacked already. After a pack is bought and unpacked it's there twice, and nobody thinks of the ZIP any more.

A ZIP has a list with the size and the checksum of each file in it. So only the list is read, and what was unpacked. Every single
file has to be there, in the same folders, with the same content. When one was renamed, changed or deleted the ZIP is worth keeping.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
import zipfile
import zlib
from typing import BinaryIO, Callable, List, NamedTuple, Optional, Set, Tuple

from . import system
from .checks import PIECE, alike, open_quietly

EXTRA = re.compile(r"(^|/)(__MACOSX/|\._|(\.DS_Store|Thumbs\.db|desktop\.ini|Icon\r)$)", re.I)  # what Macs and Windows add by themselves
ODD = re.compile(r"(^|/)\.{0,2}(/|$)|[:\\\x00-\x1f]")  # a name that leads somewhere else


class Inside(NamedTuple):
    names: Tuple[str, ...]  # what it can be called, see spelled()
    size: int
    crc: int


class Unpacked(NamedTuple):
    top: str  # the folder of the page that it's in
    place: str  # where it is in there, with "/"
    left_out: str  # outer folders of the ZIP that aren't there, or have another name now

    def path(self, name: str) -> str:
        return os.path.join(self.top, *filter(None, self.place.split("/")), *name[len(self.left_out):].split("/"))

    def folder(self, found: List[str]) -> str:
        """The pack's own folder: "Downloads/Pack" when it was unpacked in Downloads and all of its files are in "Pack"."""
        place = os.path.relpath(os.path.commonpath(list(map(os.path.dirname, found))), self.top).replace(os.sep, "/")
        return "" if place == "." else place


def spelled(info: zipfile.ZipInfo) -> Tuple[str, ...]:
    """Old ZIPs, and those from Macs, don't say in which letters their names are. Each program guesses, so any of these can be right."""
    names = [info.filename]
    if not info.flag_bits & 0x800 and not info.filename.isascii():
        for letters in ("oem", "utf-8") if sys.platform == "win32" else ("utf-8",):
            try:
                names.append(info.filename.encode("cp437").decode(letters))
            except ValueError:
                pass
    if system.MAC:  # "é" can be one letter or two, in the ZIP and on the drive. Not every drive takes one for the other
        names += [unicodedata.normalize(form, name) for name in names for form in ("NFC", "NFD")]
    return tuple(dict.fromkeys(names))


def inside(file: BinaryIO) -> List[Inside]:
    """All that's in a ZIP. Nothing when a name in it is odd."""
    with zipfile.ZipFile(file) as archive:
        found = [Inside(spelled(info), info.file_size, info.CRC) for info in archive.infolist() if not info.is_dir() and not EXTRA.search(info.filename)]
    return [] if any(ODD.search(name) for each in found for name in each.names) else found


def where(name: str, top: str, place: str) -> Unpacked:
    """Where a ZIP was unpacked when this file came out of it as "name". The outer folders may have another name since."""
    parts, others, same = name.split("/"), place.split("/"), 1
    while same < min(len(parts), len(others)) and alike(parts[-1 - same]) == alike(others[-1 - same]):
        same += 1
    return Unpacked(top, "/".join(others[:-same]), "".join(part + "/" for part in parts[:-same]))


def paths(files: List[Inside], at: Unpacked) -> Optional[List[str]]:
    """Where each file is. None: one of them isn't there, or only in a cloud, or it has another size."""
    found = []
    for each in files:
        for name in each.names:
            path = at.path(name) if name.startswith(at.left_out) else ""
            try:
                seen = os.stat(path) if path else None
            except OSError:
                continue
            if seen and seen.st_size == each.size and not system.only_in_cloud(seen):
                found.append(path)
                break
        else:
            return None
    return found


def checksum(path: str, on: Callable[[int], None]) -> int:
    found = 0
    with open_quietly(path) as file:
        for piece in iter(lambda: file.read(PIECE), b""):
            found = zlib.crc32(piece, found)
            on(len(piece))
    return found


def is_whole(pack: str, at: Unpacked, going: Set[str], on: Callable[[], None]) -> bool:
    """Whether all of a ZIP is still unpacked there, read once more. going: what goes too, so it doesn't count."""
    with open_quietly(pack) as file:
        files = inside(file)
    found = paths(files, at)
    return bool(found) and not any(system.key(os.path.realpath(path)) in going for path in found) and all(checksum(path, lambda _: on()) == each.crc for path, each in zip(found, files))
