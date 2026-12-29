"""Builds the measuring library of Audio Monitor: native/dqm becomes build/native/dqm.dll. dqm-checked.dll beside it is the same, but it
stops the program at the first undefined step in C, and it can make up a program to listen to. Only the tests use it.

    .venv/Scripts/python.exe tools/native/make.py

It has to run after every change in native/dqm, in api/meters.json, whose options become build/native/made/settings.h, and in layout.py, the memory that the plugin shares. The tests never build: they say so when
the library is older than its sources.
The compiler is the pinned zig of tools/mac/pieces.json, and it works for every 64-bit PC, so without processor extras."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout  # noqa: E402

SOURCES, LIST, BUILT = ROOT / "native" / "dqm", ROOT / "api" / "meters.json", ROOT / "build" / "native"
LIBRARIES = {"dqm.dll": ("-O2", "-s"), "dqm-checked.dll": ("-O1", "-fsanitize=undefined", "-fsanitize-trap=undefined", "-DDQM_CHECKED")}
FLAGS = ("-target", "x86_64-windows-gnu", "-shared", "-std=c11", "-Wall", "-Wextra", "-Werror", "-fno-math-errno", "-fvisibility=hidden", f"-I{BUILT / 'made'}")


def sources() -> List[Path]:
    """Whatever the library is made from."""
    return [path for path in sorted(SOURCES.rglob("*")) if path.suffix in (".c", ".h")] + [LIST, Path(layout.__file__).resolve(), Path(__file__).resolve()]


def stale() -> List[Path]:
    """The sources that are newer than the libraries. All of them, when there's no library yet."""
    libraries = [BUILT / name for name in LIBRARIES]
    built = min(path.stat().st_mtime for path in libraries) if all(path.exists() for path in libraries) else 0
    return [path for path in sources() if path.stat().st_mtime > built]


def settings_h() -> str:
    """The list for C: the meters' places, and the options that the library acts on, each with its least, most and default value."""
    made = json.loads(LIST.read_text(encoding="utf-8"))
    lines = ["/* Written by tools/native/make.py from api/meters.json. */",
             f"enum {{ {', '.join('M_' + meter['key'].upper() for meter in made['meters'])}, METERS }};",
             "#define DQM_OPTIONS(X) \\"]
    for option in made["options"]:
        if option["in"] == "dqm":
            least, most = (option["min"], option["max"]) if option["kind"] == "range" else (0, len(option.get("choices", "01")) - 1)
            lines.append(f"    X({option['key'].upper().replace('.', '_')}, \"{option['key']}\", {least}, {most}, {option['default']}) \\")
    return "\n".join(lines) + "\n\n"


def dll() -> Path:
    """Builds both, and gives where dqm.dll is."""
    sys.path.insert(0, str(ROOT / "tools" / "mac"))
    from build import unpacked  # it fetches the compiler, when this computer hasn't got it yet

    zig = next(unpacked("zig").rglob("zig.exe"))
    (BUILT / "made").mkdir(parents=True, exist_ok=True)
    since = time.time()
    (BUILT / "made" / "settings.h").write_text(settings_h(), encoding="utf-8")
    layout.write()

    def build(name: str) -> None:
        new = BUILT / f"new-{name}"
        call = [str(zig), "cc", *FLAGS, *LIBRARIES[name], "-o", str(new), *map(str, sorted(SOURCES.glob("*.c"))), "-lole32", "-lksuser"]
        said = subprocess.run(call, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        if said.returncode:
            raise SystemExit(said.stdout)
        os.utime(new, (since, since))  # a source that somebody changed meanwhile is newer, and stale() names it
        os.replace(new, BUILT / name)

    with ThreadPoolExecutor() as both:
        list(both.map(build, LIBRARIES))
    return BUILT / "dqm.dll"


if __name__ == "__main__":
    began = time.time()
    made = dll()
    print(f"{made.relative_to(ROOT).as_posix()}: {made.stat().st_size / 1000:.0f} KB, in {time.time() - began:.1f} s")
