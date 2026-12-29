"""How long songs and loops are, for the File manager's list.

A few places in each file are all it reads, so hundreds of them take no time. What a file says about itself counts as true here:
it's only shown. (On dawqol.com, where Stems are billed by the minute, api/lengths.py measures it.)
"""

from __future__ import annotations

import os
import struct
from typing import BinaryIO

from .checks import PIECE, SYNC, after, endless, is_aac, mp3_frame, open_quietly, read_at, starts
from .system import MAC, only_in_cloud

FIRST = 256 * 1024  # bytes: enough of nearly every MP3 to see how fast it goes
AAC_HERTZ = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
ABOUT_WMA = bytes.fromhex("a1dcab8c47a9cf118ee400c00c205365")  # the part of a WMA that says how long it is


def length_of(path: str) -> float:
    """Its seconds, or 0 when it doesn't say or it isn't a sound. What's in it counts, not its name."""
    try:
        if MAC and only_in_cloud(os.stat(path)):  # reading it would download all of it first. Windows can be told not to
            return 0
        with open_quietly(path) as file:
            size = file.seek(0, 2)
            head = read_at(file, 0, 16)
            read = (wave if head[:4] in (b"RIFF", b"RIFX", b"RF64", b"BW64") else aiff if head[:4] == b"FORM" else ogg if head[:4] == b"OggS"
                    else mp4 if head[4:8] == b"ftyp" else wma if head[:4] == b"\x30\x26\xb2\x75" else frames)
            seconds = read(file, size)
    except (OSError, struct.error, IndexError, ZeroDivisionError, OverflowError, ValueError):
        return 0
    return round(seconds, 2) if 0 < seconds < 10 ** 7 else 0


def wave(file: BinaryIO, size: int) -> float:
    order, at, rate, big = ">" if read_at(file, 0, 4) == b"RIFX" else "<", 12, 0, 0
    for _ in range(1000):
        part = read_at(file, at, 8)
        if len(part) < 8:
            break
        name, length = part[:4], struct.unpack(order + "I", part[4:])[0]
        if name == b"ds64":  # the real lengths of one over 4 GB
            big = struct.unpack("<Q", read_at(file, at + 16, 8))[0]
        elif name == b"fmt ":
            kind, _, hertz, rate, width = struct.unpack(order + "HHIIH", read_at(file, at + 8, 14))
            if kind in (1, 3, 0xFFFE) or not rate:  # plain samples: some programs write a wrong rate, and the rest always fits
                rate = hertz * width
        elif name == b"data":
            there = size - at - 8
            return min(there, (big or there) if endless(length) or not length else length) / rate
        at = after(file, at, length)
    return 0


def aiff(file: BinaryIO, size: int) -> float:
    at = 12
    for _ in range(1000):
        part = read_at(file, at, 8)
        if len(part) < 8:
            break
        if part[:4] == b"COMM":
            _, count, _, exponent, digits = struct.unpack(">HIHHQ", read_at(file, at + 8, 18))
            return count / (digits * 2.0 ** ((exponent & 0x7FFF) - 16383 - 63))  # the rate is a number of 80 bits
        at = after(file, at, struct.unpack(">I", part[4:])[0])
    return 0


def after_tags(file: BinaryIO) -> int:
    """Where the sound of a file begins that has its title and cover in front."""
    at = 0
    for _ in range(20):
        head = read_at(file, at, 10)
        if head[:3] != b"ID3" or len(head) < 10:
            break
        at += 10 + sum((byte & 0x7F) << shift for byte, shift in zip(head[6:10], (21, 14, 7, 0)))
    return at


def frames(file: BinaryIO, size: int) -> float:
    """An MP3, or one of the others that can have the same tags in front: FLAC and AAC."""
    at = after_tags(file)
    head = read_at(file, at, 26)
    if head[:4] == b"fLaC":
        bits = int.from_bytes(head[18:26], "big")  # 20 for the rate, 3 for the channels, 5 for how fine it is, 36 for the samples
        return (bits & (1 << 36) - 1) / (bits >> 44)
    if is_aac(head):
        return aac(file, at, size)
    for at, much in ((at, FIRST), *((later, PIECE) for later in range(at, min(size, at + 8 * PIECE), PIECE - 4096))):  # a cover can be big, and some programs note its size wrong
        piece = read_at(file, at, much)
        begin = next((match.start() for match in SYNC.finditer(piece) if starts(piece, match.start(), at, size)), -1)
        if begin >= 0:
            return mp3(piece, begin, size - at - begin - (128 if read_at(file, max(0, size - 128), 3) == b"TAG" else 0))
    return 0


def mp3(piece: bytes, begin: int, left: int) -> float:
    """piece: where its sound begins, and what's after that. left: the bytes from there to its end."""
    version, layer = piece[begin + 1] >> 3 & 3, 4 - (piece[begin + 1] >> 1 & 3)
    hertz = (44100, 48000, 32000)[piece[begin + 2] >> 2 & 3] // {3: 1, 2: 2, 0: 4}[version]
    each = (384 if layer == 1 else 1152 if layer == 2 or version == 3 else 576) / hertz  # seconds in one frame
    for name, count in ((b"Xing", 8), (b"Info", 8), (b"VBRI", 14)):  # the encoder's note about how many there are
        mark = piece.find(name, begin, begin + 200)
        if mark >= 0 and (name == b"VBRI" or piece[mark + 7] & 1):
            found = int.from_bytes(piece[mark + count:mark + count + 4], "big")
            if found:
                return found * each
    many, at = 0, begin
    while many < 2000 and mp3_frame(piece[at:at + 4]):  # without that note: as the first ones are, all of them are
        at, many = at + mp3_frame(piece[at:at + 4]), many + 1
    return left / (at - begin) * many * each


def aac(file: BinaryIO, start: int, size: int) -> float:
    piece, at, many = read_at(file, start, FIRST), 0, 0
    hertz = AAC_HERTZ[piece[2] >> 2 & 15]
    while many < 2000 and at + 7 <= len(piece) and is_aac(piece[at:at + 2]):
        length = (piece[at + 3] & 3) << 11 | piece[at + 4] << 3 | piece[at + 5] >> 5
        if length < 7:
            break
        at, many = at + length, many + 1
    return (size - start) / at * many * 1024 / hertz


def ogg(file: BinaryIO, size: int) -> float:
    head = read_at(file, 0, 300)
    first = head[27 + head[26]:]
    if first[:7] == b"\x01vorbis":
        hertz, before = struct.unpack("<I", first[12:16])[0], 0
    elif first[:8] == b"OpusHead":
        hertz, before = 48000, struct.unpack("<H", first[10:12])[0]  # samples in front that no player plays
    elif first[:5] == b"\x7fFLAC":
        hertz, before = int.from_bytes(first[27:35], "big") >> 44, 0
    else:
        return 0
    tail = read_at(file, max(0, size - 70_000), 70_000)  # a page has 65 KB at most
    at = len(tail)
    while True:
        at = tail.rfind(b"OggS", 0, at)
        if at < 0:
            return 0
        done = struct.unpack("<q", tail[at + 6:at + 14])[0]  # how many samples are over by the end of this page. -1: it doesn't end one
        if done >= 0:
            return (done - before) / hertz


def mp4(file: BinaryIO, size: int) -> float:
    movie = box(file, 0, size, b"moov")
    about = movie and box(file, *movie, b"mvhd")
    if not about:
        return 0
    data = read_at(file, about[0], 32)
    scale, length = struct.unpack(">IQ", data[20:32]) if data[0] == 1 else struct.unpack(">II", data[12:20])
    more = box(file, *movie, b"mvex")
    whole = more and box(file, *more, b"mehd")  # songs in fragments say it here instead
    if whole:
        data = read_at(file, whole[0], 12)
        length = struct.unpack(">Q", data[4:12])[0] if data[0] == 1 else struct.unpack(">I", data[4:8])[0]
    return length / scale if length not in (2 ** 32 - 1, 2 ** 64 - 1) else 0


def box(file: BinaryIO, at: int, end: int, name: bytes):
    """Where the first part of an M4A with this name has what's in it: from and to."""
    for _ in range(1000):
        head = read_at(file, at, 16)
        if at + 8 > end or len(head) < 8:
            break
        length, skip = struct.unpack(">I", head[:4])[0], 8
        if length == 1:
            length, skip = struct.unpack(">Q", head[8:16])[0], 16
        length = length or end - at
        if length < skip:
            break
        if head[4:8] == name:
            return at + skip, at + length
        at += length
    return None


def wma(file: BinaryIO, size: int) -> float:
    head = read_at(file, 0, 65536)
    at = head.find(ABOUT_WMA)
    if at < 0:
        return 0
    length, _, early = struct.unpack("<QQQ", head[at + 64:at + 88])  # in ten millionths of a second, and in thousandths what a player loads before it begins
    return length / 10 ** 7 - early / 1000
