"""What the loader and its meters say to each other, through a pipe on this computer.

A message is its length (4 bytes, little-endian), a letter for its kind and what it says. J is JSON. Other kinds are skipped, so a
newer one of the two can say more than the older one understands."""
from __future__ import annotations

import json
import struct
from typing import List

MOST = 1024 * 1024  # bytes after the length


class Broken(Exception):
    """This can't be right, and where the next message begins isn't known any more."""


def pack(message: dict) -> bytes:
    said = b"J" + json.dumps(message, separators=(",", ":")).encode("ascii")
    if len(said) > MOST:
        raise Broken(f"{len(said)} bytes are too many for one message")
    return struct.pack("<I", len(said)) + said


class Reader:
    def __init__(self) -> None:
        self._waiting = bytearray()
        self._broken = False

    def feed(self, data: bytes) -> List[dict]:
        """What has arrived since the last time, whole messages only."""
        if self._broken:
            raise Broken("something before this was broken")
        self._waiting += data
        found = []
        try:
            while len(self._waiting) >= 4:
                length = struct.unpack_from("<I", self._waiting)[0]
                if not 0 < length <= MOST:
                    raise Broken(f"a message of {length} bytes")
                if len(self._waiting) < 4 + length:
                    break
                said = bytes(self._waiting[4:4 + length])
                del self._waiting[:4 + length]
                if said[:1] != b"J":
                    continue
                message = json.loads(said[1:].decode("utf-8"))
                if not isinstance(message, dict):
                    raise Broken("a message that is no object")
                found.append(message)
        except ValueError as problem:  # no JSON, or no text
            self._broken = True
            raise Broken(str(problem)) from problem
        except Broken:
            self._broken = True
            raise
        return found
