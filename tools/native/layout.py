"""The memory that the plugin "dawqol Monitor" shares with the meters: what lies where in it, written once. tools/native/make.py makes two
files from it: build/native/made/shared.h for the plugin and dqm, and dawqol/monitor_shared.py for the loader.

Version 1 never changes once anybody has the plugin: an older one stays in a DAW that's open, and a newer loader reads it. What's new gets
a version, a name and a place of its own."""
from pathlib import Path
from typing import Dict, Tuple

ROOT = Path(__file__).resolve().parent.parent.parent
FOR_C, FOR_PYTHON = ROOT / "build" / "native" / "made" / "shared.h", ROOT / "dawqol" / "monitor_shared.py"

NAME, MAGIC, VERSION, SLOTS, RING, PAGE = "Local\\dawqol-monitor-v1", 0x314D5144, 1, 16, 65536, 4096
BYTES = PAGE + SLOTS * PAGE + SLOTS * RING * 8
KNOWN = ("name", "index", "colour", "order", "main", "volume", "pan", "mute", "latency", "kind", "kind_order", "location", "uid")

# What stands for each kind: in C, in Python's struct, and its bytes. a32 and a64 are atomic
KINDS = {"u32": ("uint32_t", "I", 4), "i32": ("int32_t", "i", 4), "u64": ("uint64_t", "Q", 8), "i64": ("int64_t", "q", 8), "f64": ("double", "d", 8), "u16": ("uint16_t", "H", 2),
         "a32": ("_Atomic uint32_t", "I", 4), "a64": ("_Atomic uint64_t", "Q", 8)}
HEAD = "u32 magic, version, head_bytes, slot_bytes, slots, ring_frames"
SLOT = """
    a64 owner                                               # whose it is: the process, and a number of the copy's own above it. 0 is free
    a32 state; u32 plugin                                   # 2: all of it is filled in. 10000 is the plugin's 1.0.0
    u64 started, instance                                   # when the process started, as Windows counts, and when this copy took the slot
    a32 active, processing, setup_mode, block_mode, bits, largest
    a32 epoch; u32 channels; f64 rate; u64 epoch_at         # epoch is odd while these three change. The first frame that has them
    a64 reserved, frames, calls, called_at, rendered        # written up to here, and there up to here. When it was last called. Up to here it was a render
    a32 last, smallest, biggest, empty                      # frames in a call, and calls with nothing in them
    a64 empty_at, quiet                                     # when the last of those came, and VST3's silence flags
    a32 seq; u32 flags; u64 at_frame, at_time               # seq is odd while the song's place changes. VST3's state, for this frame, at this time
    f64 tempo; i32 beats, unit; i64 song_frames; f64 song, bar, loop_from, loop_to
    a32 names; u32 known                                    # names is odd while the channel's change. Which of them the DAW has said
    i64 index, colour, kind_order, location
    i32 order, main; f64 volume, pan; i32 mute; u32 latency
    u16 host[128], channel[128], kind[128], uid[128]"""


def fields(text: str) -> Tuple[Dict[str, Tuple[int, str, int]], int]:
    """Where each one is, its kind and how many of it, and the bytes that all of them take. Each lies where its size divides."""
    found, at = {}, 0
    for part in "; ".join(line.split("#")[0] for line in text.splitlines()).split(";"):
        kind, _, names = part.strip().partition(" ")
        for name in filter(None, (each.strip() for each in names.split(","))):
            name, _, count = name.rstrip("]").partition("[")
            size, many = KINDS[kind][2], int(count or 1)
            at = (at + size - 1) // size * size
            found[name] = (at, kind, many)
            at += size * many
    return found, at


def c_struct(name: str, text: str, whole: int) -> str:
    found, size = fields(text)
    lines = [f"typedef struct {name} {{", *(f"    {KINDS[kind][0]} {field}{f'[{many}]' if many > 1 else ''};" for field, (_, kind, many) in found.items()), f"    uint8_t rest_[{whole - size}];", f"}} {name};",
             *(f'_Static_assert(offsetof({name}, {field}) == {at}, "{name}.{field}");' for field, (at, _, _) in found.items()), f'_Static_assert(sizeof({name}) == {whole}, "{name}");']
    return "\n".join(lines)


def header() -> str:
    """For C: SharedHead, SharedSlot, Shared, and the numbers."""
    name = NAME.replace("\\", "\\\\")
    return "\n".join(["/* Written by tools/native/make.py from tools/native/layout.py. */", "#ifndef DAWQOL_SHARED_H", "#define DAWQOL_SHARED_H", "#include <stdatomic.h>", "#include <stddef.h>", "#include <stdint.h>",
                      f'#define SHARED_NAME "{name}"', f"#define SHARED_MAGIC {MAGIC:#x}u", f"#define SHARED_VERSION {VERSION}u", f"#define SHARED_SLOTS {SLOTS}u", f"#define SHARED_RING {RING}u",
                      f"enum {{ {', '.join(f'KNOWS_{each.upper()} = {1 << bit}' for bit, each in enumerate(KNOWN))} }};", c_struct("SharedHead", HEAD, PAGE), c_struct("SharedSlot", SLOT, PAGE),
                      "typedef struct Shared { SharedHead head; SharedSlot slots[SHARED_SLOTS]; float rings[SHARED_SLOTS][SHARED_RING][2]; } Shared;", f'_Static_assert(sizeof(Shared) == {BYTES}, "Shared");', "#endif", ""])


def module() -> str:
    """For Python: dawqol/monitor_shared.py."""
    slot = "\n".join(f'    "{name}": ({at}, "{KINDS[kind][1]}", {many}),' for name, (at, kind, many) in fields(SLOT)[0].items())
    return f'''"""What lies where in the memory that the plugin "dawqol Monitor" shares. Written by tools/native/make.py from tools/native/layout.py."""
import struct
from typing import Any, Dict, Tuple

NAME = "{NAME.replace(chr(92), chr(92) * 2)}"
MAGIC, VERSION, SLOTS, RING, BYTES = {MAGIC:#x}, {VERSION}, {SLOTS}, {RING}, {BYTES}
HEAD = struct.pack("<6I", MAGIC, VERSION, {PAGE}, {PAGE}, SLOTS, RING)  # what it begins with
KNOWN = {{{", ".join(f'"{name}": {1 << bit}' for bit, name in enumerate(KNOWN))}}}  # what the DAW has said about the channel, in a slot's "known"
SLOT: Dict[str, Tuple[int, str, int]] = {{  # where in the slot, the letter that struct has for it, and how many
{slot}
}}


def slot_at(number: int) -> int:
    return {PAGE} * (1 + number)


def ring_at(number: int) -> int:
    return {PAGE} * (1 + SLOTS) + number * RING * 8


def read(raw: bytes) -> Dict[str, Any]:
    """One slot, as it stands there. A text ends at its first zero, and at the latest where its place does."""
    found: Dict[str, Any] = {{}}
    for name, (at, letter, many) in SLOT.items():
        if many > 1:
            found[name] = raw[at:at + 2 * many].decode("utf-16-le", "replace").split("\\0")[0]
        else:
            found[name] = struct.unpack_from("<" + letter, raw, at)[0]
    return found
'''


def write() -> None:
    """Both, and only what's different: whatever is built from them is stale as soon as they're newer."""
    for path, text in ((FOR_C, header()), (FOR_PYTHON, module())):
        data = text.encode("utf-8")
        if not path.is_file() or path.read_bytes() != data:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
