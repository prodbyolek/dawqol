"""Builds the loader for Windows: dist/dawqol.exe, with Audio Monitor's measuring library in it. Once there's a certificate, both are signed.
The plugin "dawqol Monitor" goes in as tools/native/plugin.py keep left it in native/plugin/kept, and only when that's still true.

    .venv/Scripts/python.exe tools/pack.py                 builds it
    .venv/Scripts/python.exe tools/pack.py <folder>        builds the one of another folder, like an older loader with a fix in it: only
                                                           PyInstaller runs there when it has no tools/native/make.py
    .venv/Scripts/python.exe tools/pack.py check <.exe>    says who signed it, and ends with 1 when nobody did

How to sign is one line in ~/.ssh/dawqol_signing.txt, which stays on this computer: signtool.exe and what it's given, without the file.

    "C:/Program Files (x86)/Windows Kits/10/bin/10.0.26100.0/x64/signtool.exe" sign /sha1 <the certificate's> /d dawqol /fd sha256 /tr <a time server> /td sha256

The certificate itself stays where its seller keeps it, on a token or in a cloud. Nothing here prints anything of that line."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from runpy import run_path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
LINE = Path.home() / ".ssh" / "dawqol_signing.txt"
POWERSHELL = Path(os.environ.get("SystemRoot", "C:/Windows"), "System32/WindowsPowerShell/v1.0/powershell.exe")
WHO = """[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
$found = Get-AuthenticodeSignature -LiteralPath $env:DAWQOL_FILE
if ($found.SignerCertificate -and $found.Status -ne 'HashMismatch') { $found.SignerCertificate.GetNameInfo('SimpleName', $false) }"""


def signing(path: Path = LINE) -> Optional[List[str]]:
    """The words of that line. None, when there's no certificate yet."""
    if not path.exists():
        return None
    words = shlex.shlex(path.read_text(encoding="utf-8-sig"), posix=True)
    words.whitespace_split, words.escape, words.commenters = True, "", ""  # a backslash only parts folders here
    line = list(words)
    if not {"/tr", "-tr"} & {word.lower() for word in line[:-1]}:
        raise SystemExit("~/.ssh/dawqol_signing.txt has no timestamp in it: /tr and the address of a time server. Without one, a signature ends with its certificate.")
    return line


def sign(file: Path, line: List[str], run=subprocess.run) -> None:
    """Signs it where it lies. The time that it was changed stays, so it isn't newer than what it was made from."""
    when = file.stat().st_mtime
    said = run([*line, str(file)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    if said.returncode:
        words = said.stdout
        for word in sorted(set(line) - {"sign"}, key=len, reverse=True):
            words = re.sub(re.escape(word), "…", words, flags=re.IGNORECASE)
        raise SystemExit(f"signtool couldn't sign {file.name}, so it's of no use. It says:\n{words}")
    os.utime(file, (when, when))


def publisher(exe: Path, run=subprocess.run) -> str:
    """Whose name Windows shows for it. "" when nobody signed it, or when it was changed since then."""
    said = run([str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", WHO], env={**os.environ, "DAWQOL_FILE": str(exe)},
               stdout=subprocess.PIPE, encoding="utf-8")
    return said.stdout.strip()


def kept(root: Path, line: Optional[List[str]]) -> None:
    """The plugin goes in as it's kept: exactly the files that dawqol/monitor_bundle.py lists, made from the sources as they are, and signed once
    there's a certificate. Signing makes other bytes, so that happens when it's kept, never here."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "native"))
    import plugin

    listed = run_path(str(root / "dawqol" / "monitor_bundle.py"))
    if plugin.sums(root / "native" / "plugin" / "kept" / f"{plugin.NAME}.vst3") != listed["FILES"]:
        raise SystemExit("native/plugin/kept isn't what dawqol/monitor_bundle.py lists. tools/native/plugin.py keep puts it right, so there's no loader")
    if plugin.fingerprint(root) != listed["SOURCES"]:
        raise SystemExit("The plugin's sources have changed since it was kept: tools/native/plugin.py build, then keep, so there's no loader")
    if line and not listed["SIGNED"]:
        raise SystemExit("There's a certificate now, and the kept plugin isn't signed: tools/native/plugin.py keep says what to do, so there's no loader")


def pack(run=subprocess.run, root: Optional[Path] = None) -> Path:
    """Builds the library and the loader, and gives where the loader is. When anything goes wrong, there's no dist/dawqol.exe, so nobody
    releases the last one or one without a signature by mistake. root: another folder than this project."""
    root = root or ROOT
    exe, library, line = root / "dist" / "dawqol.exe", root / "build" / "native" / "dqm.dll", signing(LINE)
    if not root.is_dir():
        raise SystemExit(f"There's no folder {root}, so there's no loader")

    def build(*words: str) -> None:
        if run([sys.executable, *words], cwd=root).returncode:
            raise SystemExit(f"{words[-1]} went wrong, so there's no loader")

    try:
        if (root / "dawqol" / "monitor_bundle.py").exists():
            kept(root, line)
        if (root / "tools" / "native" / "make.py").exists():  # an older loader may have neither
            build("tools/native/make.py")
            if line:
                sign(library, line, run)
        since = max(time.time(), library.stat().st_mtime if library.exists() else 0)
        build("-m", "PyInstaller", "--noconfirm", "tools/dawqol.spec")
        os.utime(exe, (since, since))  # what somebody changed while it was built is newer now, and server/release.sh names it
        if line:
            sign(exe, line, run)
            name = publisher(exe, run)
            if not name:
                raise SystemExit("dawqol.exe has no signature, although signtool found nothing wrong")
    except BaseException:  # Ctrl+C too
        exe.unlink(missing_ok=True)
        raise
    print(f"Signed by {name}" if line else "This loader isn't signed: there's no ~/.ssh/dawqol_signing.txt", flush=True)
    return exe


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:2] == ["check"]:
        found = publisher(Path(sys.argv[2]))
        print(f"Signed by {found}" if found else "Nobody signed it")
        sys.exit(0 if found else 1)
    made = pack(root=Path(sys.argv[1]).resolve() if sys.argv[1:] else None)
    print(f"{made.as_posix()}: {made.stat().st_size / 1e6:.1f} MB")
