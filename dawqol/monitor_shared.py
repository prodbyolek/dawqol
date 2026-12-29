"""What lies where in the memory that the plugin "dawqol Monitor" shares. Written by tools/native/make.py from tools/native/layout.py."""
import struct
from typing import Any, Dict, Tuple

NAME = "Local\\dawqol-monitor-v1"
MAGIC, VERSION, SLOTS, RING, BYTES = 0x314d5144, 1, 16, 65536, 8458240
HEAD = struct.pack("<6I", MAGIC, VERSION, 4096, 4096, SLOTS, RING)  # what it begins with
KNOWN = {"name": 1, "index": 2, "colour": 4, "order": 8, "main": 16, "volume": 32, "pan": 64, "mute": 128, "latency": 256, "kind": 512, "kind_order": 1024, "location": 2048, "uid": 4096}  # what the DAW has said about the channel, in a slot's "known"
SLOT: Dict[str, Tuple[int, str, int]] = {  # where in the slot, the letter that struct has for it, and how many
    "owner": (0, "Q", 1),
    "state": (8, "I", 1),
    "plugin": (12, "I", 1),
    "started": (16, "Q", 1),
    "instance": (24, "Q", 1),
    "active": (32, "I", 1),
    "processing": (36, "I", 1),
    "setup_mode": (40, "I", 1),
    "block_mode": (44, "I", 1),
    "bits": (48, "I", 1),
    "largest": (52, "I", 1),
    "epoch": (56, "I", 1),
    "channels": (60, "I", 1),
    "rate": (64, "d", 1),
    "epoch_at": (72, "Q", 1),
    "reserved": (80, "Q", 1),
    "frames": (88, "Q", 1),
    "calls": (96, "Q", 1),
    "called_at": (104, "Q", 1),
    "rendered": (112, "Q", 1),
    "last": (120, "I", 1),
    "smallest": (124, "I", 1),
    "biggest": (128, "I", 1),
    "empty": (132, "I", 1),
    "empty_at": (136, "Q", 1),
    "quiet": (144, "Q", 1),
    "seq": (152, "I", 1),
    "flags": (156, "I", 1),
    "at_frame": (160, "Q", 1),
    "at_time": (168, "Q", 1),
    "tempo": (176, "d", 1),
    "beats": (184, "i", 1),
    "unit": (188, "i", 1),
    "song_frames": (192, "q", 1),
    "song": (200, "d", 1),
    "bar": (208, "d", 1),
    "loop_from": (216, "d", 1),
    "loop_to": (224, "d", 1),
    "names": (232, "I", 1),
    "known": (236, "I", 1),
    "index": (240, "q", 1),
    "colour": (248, "q", 1),
    "kind_order": (256, "q", 1),
    "location": (264, "q", 1),
    "order": (272, "i", 1),
    "main": (276, "i", 1),
    "volume": (280, "d", 1),
    "pan": (288, "d", 1),
    "mute": (296, "i", 1),
    "latency": (300, "I", 1),
    "host": (304, "H", 128),
    "channel": (560, "H", 128),
    "kind": (816, "H", 128),
    "uid": (1072, "H", 128),
}


def slot_at(number: int) -> int:
    return 4096 * (1 + number)


def ring_at(number: int) -> int:
    return 4096 * (1 + SLOTS) + number * RING * 8


def read(raw: bytes) -> Dict[str, Any]:
    """One slot, as it stands there. A text ends at its first zero, and at the latest where its place does."""
    found: Dict[str, Any] = {}
    for name, (at, letter, many) in SLOT.items():
        if many > 1:
            found[name] = raw[at:at + 2 * many].decode("utf-16-le", "replace").split("\0")[0]
        else:
            found[name] = struct.unpack_from("<" + letter, raw, at)[0]
    return found
