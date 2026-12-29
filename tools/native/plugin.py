"""Builds the plugin "dawqol Monitor": native/plugin becomes build/native/dawqol Monitor.vst3, a folder as VST3 wants it. plugin-checked.dll
beside it is the same for the tests: it stops the program at the first undefined step in C, its memory is called what DAWQOL_SHARED says, and
it has storm(), which does to a few copies all that a DAW can do at once.

    .venv/Scripts/python.exe tools/native/plugin.py build
    .venv/Scripts/python.exe tools/native/plugin.py keep     what's built is the one that loaders bring along from now on
    .venv/Scripts/python.exe tools/native/plugin.py keep again     the same, when this version was kept before and nobody has it yet

It has to run after every change in native/plugin and in layout.py. The tests never build: they say so when the plugin is older than its sources.

A loader's build only takes what's kept in native/plugin/kept. Whoever has a version has exactly these bytes, and every signature makes others."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from pprint import pformat
from runpy import run_path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT / "tools" / "mac"), str(ROOT / "tools")]
import layout  # noqa: E402
import pack  # noqa: E402

# DAWs remember these in projects, and FL Studio never reads them again once it has listed the plugin. So the first two never change.
NAME, CID, VERSION = "dawqol Monitor", "3B1E8680768A4A348B39E80138C8372A", "1.0.0"
SOURCES, BUILT = ROOT / "native" / "plugin", ROOT / "build" / "native"
BUNDLE = BUILT / f"{NAME}.vst3"
LIBRARY, INFO = BUNDLE / "Contents" / "x86_64-win" / f"{NAME}.vst3", BUNDLE / "Contents" / "Resources" / "moduleinfo.json"
KEPT, MODULE = SOURCES / "kept" / BUNDLE.name, ROOT / "dawqol" / "monitor_bundle.py"
TARGET = ("-target", "x86_64-windows-gnu")
# The checked one can't have what needs a runtime of the compiler's: the DAW's functions looked at before they're called, and its own guards on the stack
WAYS = {LIBRARY: ("-O2",), BUILT / "plugin-checked.dll": ("-O1", "-fsanitize=undefined", "-fno-sanitize=function", "-fsanitize-trap=undefined", "-fno-stack-protector", "-U_FORTIFY_SOURCE", "-DCHECKED")}


def sources(root: Path = ROOT) -> List[Path]:
    """Whatever the plugin is made from: in this project, or in the folder of another one."""
    return [path for path in sorted((root / "native" / "plugin").rglob("*")) if path.suffix in (".c", ".h")] + [root / "tools" / "native" / name for name in ("layout.py", "plugin.py")]


def stale() -> List[Path]:
    """The sources that are newer than what's built. All of them, when nothing is built yet."""
    built = min((path.stat().st_mtime if path.exists() else 0) for path in (*WAYS, INFO))
    return [path for path in sources() if path.stat().st_mtime > built]


def moduleinfo() -> dict:
    """What the file says about itself, once more for DAWs that don't want to load it. VST3 knows exactly these words: one more, and nobody reads it."""
    about = {"Name": NAME, "Vendor": "dawqol", "Version": VERSION}
    return {"Name": NAME, "Version": VERSION,
            "Factory Info": {"Vendor": "dawqol", "URL": "https://dawqol.com", "E-Mail": "", "Flags": {"Unicode": True, "Classes Discardable": False, "Component Non Discardable": False}},
            "Classes": [{"CID": CID, "Category": "Audio Module Class", **about, "SDKVersion": "VST 3.8.1", "Sub Categories": ["Fx", "Analyzer"], "Class Flags": 0, "Cardinality": 2147483647, "Snapshots": []}]}


def timeless(raw: bytes) -> bytes:
    """The linker writes into it when it was made. With a number from all the rest instead, the same sources always give the same file."""
    at = int.from_bytes(raw[0x3C:0x40], "little") + 8  # TimeDateStamp, in every program's head
    raw = raw[:at] + bytes(4) + raw[at + 4:]
    return raw[:at] + hashlib.sha256(raw).digest()[:4] + raw[at + 4:]


def build() -> Path:
    """Builds both, and gives where the plugin's folder is."""
    from build import unpacked  # it fetches the compiler, when this computer hasn't got it yet

    zig, made, since = str(next(unpacked("zig").rglob("zig.exe"))), BUILT / "made", time.time()
    for folder in (made, LIBRARY.parent, INFO.parent):
        folder.mkdir(parents=True, exist_ok=True)
    layout.write()

    def run(*call: object) -> None:
        said = subprocess.run([zig, "cc", *TARGET, *map(str, call)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        if said.returncode:
            raise SystemExit(said.stdout)

    number = sum(int(part) * place for part, place in zip(VERSION.split("."), (10000, 100, 1)))
    who = (f'-DNAMED="{NAME}"', f'-DRELEASED="{VERSION}"', f"-DNUMBER={number}", "-DCLASS_ID=" + ",".join(f"0x{CID[at:at + 8]}" for at in range(0, 32, 8)))
    run("-O2", "-std=c11", "-fno-builtin", "-c", SOURCES / "mem.c", "-o", made / "mem.o")  # -fno-builtin: else memcpy would call itself
    for library, way in WAYS.items():
        parts, new = [], made / library.name
        for part in ("plug", "storm")[:1 + (library != LIBRARY)]:
            parts.append(made / f"{library.stem}-{part}.o")
            run(*way, "-std=c11", "-Wall", "-Wextra", "-Werror", "-fvisibility=hidden", *who, f"-I{SOURCES / 'vendor'}", f"-I{made}", "-c", SOURCES / f"{part}.c", "-o", parts[-1])
        run("-shared", "-s", "-nostdlib", *parts, made / "mem.o", "-lkernel32", "-ladvapi32", "-o", new)
        new.write_bytes(timeless(new.read_bytes()))
        os.utime(new, (since, since))  # a source that somebody changed meanwhile is newer, and stale() names it
        os.replace(new, library)
    INFO.write_bytes((json.dumps(moduleinfo(), indent=2) + "\n").encode("utf-8"))
    os.utime(INFO, (since, since))
    return BUNDLE


def fingerprint(root: Path = ROOT) -> str:
    """One word for all that it's made from."""
    parts = [part for path in sources(root) for part in (path.relative_to(root).as_posix().encode(), hashlib.sha256(path.read_bytes()).digest())]
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def sums(bundle: Path) -> Dict[str, str]:
    """Every file in there, and its SHA-256."""
    return {path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(bundle.rglob("*")) if path.is_file()}


def keep(again: bool = False, run=subprocess.run) -> Path:
    """What's built is the one for loaders now, signed when there's a certificate. again: nobody has this version yet, so it may be another one."""
    old = stale()
    if old:
        raise SystemExit(f"{old[0].name} is newer than what's built: tools/native/plugin.py build comes first")
    line, built, library = pack.signing(pack.LINE), sums(BUNDLE), LIBRARY.relative_to(ROOT / "build" / "native" / BUNDLE.name).as_posix()
    known = run_path(str(MODULE)) if MODULE.exists() else {}
    listed = {"VERSION": VERSION, "SIGNED": "", "SOURCES": fingerprint(), "FILES": built, "BUILT": built[library]}
    if known.get("VERSION") == VERSION and not again:
        same = {**built, library: known["FILES"].get(library)} == known["FILES"] == sums(KEPT) and built[library] == known["BUILT"]
        if not same or line and not known["SIGNED"]:
            raise SystemExit(f"{VERSION} is kept already, and this one is different. When somebody has it, raise VERSION, build and keep that. When nobody has: keep again")
        listed.update(SIGNED=known["SIGNED"], FILES=known["FILES"])
    else:
        with tempfile.TemporaryDirectory() as room:  # what's kept is always whole
            new = Path(shutil.copytree(BUNDLE, Path(room) / BUNDLE.name))
            if line:
                pack.sign(new / library, line, run)
                listed.update(SIGNED=pack.publisher(new / library, run), FILES=sums(new))
                if not listed["SIGNED"]:
                    raise SystemExit("The plugin has no signature, although signtool found nothing wrong")
            shutil.rmtree(KEPT, ignore_errors=True)
            shutil.copytree(new, KEPT)
    lines = [f"{name} = {pformat(value, width=200)}  # {about}" for (name, value), about in zip(listed.items(), (
        "it never changes for the same version", "whose name its signature has", "what tools/native/plugin.py says of its sources", "all of it, with its SHA-256", "the library's own before it was signed"))]
    MODULE.write_bytes("\n".join(['"""The plugin "dawqol Monitor" that this loader brings along. Written by tools/native/plugin.py keep."""', *lines, ""]).encode("utf-8"))
    return KEPT


if __name__ == "__main__":
    began = time.time()
    if sys.argv[1:] == ["build"]:
        build()
        print(f"{LIBRARY.relative_to(ROOT).as_posix()}: {LIBRARY.stat().st_size / 1000:.0f} KB, in {time.time() - began:.1f} s")
    elif sys.argv[1:] in (["keep"], ["keep", "again"]):
        print(f"{keep(len(sys.argv) > 2).relative_to(ROOT).as_posix()}: {VERSION}, " + (f"signed by {signed}" if (signed := run_path(str(MODULE))["SIGNED"]) else "not signed: there's no ~/.ssh/dawqol_signing.txt"))
    else:
        raise SystemExit(__doc__)
