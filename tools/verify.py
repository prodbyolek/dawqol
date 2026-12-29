"""Checks that a dawqol.exe is made of exactly the code in this repository. Only reads the program, never starts it.

    python -I tools/verify.py <path to dawqol.exe>

Run it from the repository's folder, with the Python and the PyInstaller that built the program (RELEASES.md says which
for each release). It compares what's inside the program with this folder:

- every module of dawqol/, function by function, as compiled code;
- every other file that the program carries under dawqol/, byte for byte: dawqol/'s own lists, pictures and fonts, and
  those that tools/dawqol.spec takes from elsewhere here: api/meters.json, site/monitor/notices.txt and the two files of
  Audio Monitor's plugin, as native/plugin/kept keeps them;
- the two parts compiled from C, by their SHA-256: Audio Monitor's library dawqol/dqm.dll against RELEASES.md, as
  tools/native/make.py builds it from native/dqm for every program, so no copy of it is kept here; and the plugin against
  RELEASES.md and against dawqol/monitor_bundle.py, the list that the loader itself checks before it puts the plugin in
  place. That list also notes a fingerprint of the plugin's sources, which has to be the one of native/plugin here;
- all the Python code that runs when the program starts, before dawqol's: tools/launcher.py, which starts dawqol, and
  PyInstaller's own start-up code, which it compares with the PyInstaller installed here.

A program you build yourself is never byte-identical to the one from dawqol.com, because build times and folders end up
in it. Its code is the same, and that's what this compares. It doesn't check the rest of what the program carries:
PyInstaller's bootloader, Python itself and the libraries listed in pyproject.toml.

Exit 0 only when all of that code is exactly the same as here, every file the same and every SHA-256 the one given, else 1.
"""
import ast
import dis
import hashlib
import marshal
import re
import struct
import sys
import types
from pathlib import Path

try:
    import PyInstaller
    from PyInstaller.archive.readers import CArchiveReader
except ImportError:
    PyInstaller = CArchiveReader = None

FOLDER = Path(__file__).resolve().parent.parent  # the repository: tools/verify.py sits in it
# The end of every program PyInstaller makes: its archive's "cookie", which also notes the Python it was built with.
COOKIE_MAGIC, COOKIE_FORMAT = b"MEI\014\013\012\013\016", "!8sIIII64s"
# The files that the program carries under dawqol/ but that lie elsewhere here: tools/dawqol.spec takes them from there.
KEPT = "native/plugin/kept/dawqol Monitor.vst3/Contents"
ELSEWHERE = {"dawqol/meters.json": "api/meters.json", "dawqol/notices.txt": "site/monitor/notices.txt",
             "dawqol/plugin/moduleinfo.json": f"{KEPT}/Resources/moduleinfo.json", "dawqol/plugin/dawqol Monitor.vst3": f"{KEPT}/x86_64-win/dawqol Monitor.vst3"}
# What's compiled from C. RELEASES.md gives the SHA-256 of each for each version. dqm.dll is built anew for every program: no copy of it is kept here
COMPILED, NOT_KEPT = ("dawqol/dqm.dll", "dawqol/plugin/dawqol Monitor.vst3"), ("dawqol/dqm.dll",)
BUNDLE_LIST = "dawqol/monitor_bundle.py"  # the plugin's files with their SHA-256, and the fingerprint of its sources

# From here to sources(): the comparison of try/same.py, which was proven on real releases. Pythons newer than 3.9 add
# co_qualname and co_exceptiontable and keep line numbers in co_linetable; getattr gives None where a Python has none.

FIELDS = ("co_name", "co_argcount", "co_posonlyargcount", "co_kwonlyargcount", "co_nlocals", "co_stacksize", "co_flags",
          "co_code", "co_names", "co_varnames", "co_freevars", "co_cellvars", "co_qualname", "co_exceptiontable")
LINES = ("co_firstlineno", "co_linetable" if hasattr(types.CodeType, "co_linetable") else "co_lnotab")


def constant(value, lines):
    if isinstance(value, types.CodeType):
        return shape(value, lines)
    if isinstance(value, frozenset):
        return ("frozenset", tuple(sorted(map(repr, value))))
    if isinstance(value, tuple):
        return ("tuple", tuple(constant(v, lines) for v in value))
    return type(value).__name__, repr(value)


def shape(code, lines):
    """Everything a function is, with or without its line numbers (without the path it was built in)."""
    return tuple(getattr(code, f, None) for f in FIELDS + (LINES if lines else ())) + (tuple(constant(c, lines) for c in code.co_consts),)


def functions(code, prefix=""):
    found = {prefix or "<module>": code}
    for part in code.co_consts:
        if isinstance(part, types.CodeType):
            name = f"{prefix}.{part.co_name}" if prefix else part.co_name
            while name in found:
                name += "'"
            found.update(functions(part, name))
    return found


def own(code):
    """One function without what's inside it, so that a change is only shown where it is."""
    return tuple(getattr(code, f, None) for f in FIELDS) + (tuple(("code", c.co_name) if isinstance(c, types.CodeType) else constant(c, False) for c in code.co_consts),)


def packed(exe):
    """What's inside the program: dawqol's compiled modules, the files under dawqol/, and the code that runs at start
    (PyInstaller marks its boot modules "m" or "M", and the scripts it runs one after the other "s"). marshal, as
    PyInstaller's own pyz.extract, only builds code objects and plain values, and nothing here ever runs them: they're
    only compared. It isn't meant for hostile data, so a program made to break it could make this stop, not run it."""
    archive = CArchiveReader(exe)
    pyz = archive.open_embedded_archive("PYZ.pyz")
    code = {name: pyz.extract(name) for name in pyz.toc if name == "dawqol" or name.startswith("dawqol.")}
    data = {name.replace("\\", "/"): archive.extract(name) for name in archive.toc if name.replace("\\", "/").startswith("dawqol/")}
    start = {name: (entry[-1], marshal.loads(archive.extract(name))) for name, entry in archive.toc.items() if entry[-1] in ("m", "M", "s")}
    return code, data, start


def sources(folder):
    code = {}
    for path in sorted((folder / "dawqol").rglob("*.py")):
        name = ".".join(path.relative_to(folder).with_suffix("").parts)
        name = name[:-len(".__init__")] if name.endswith(".__init__") else name
        code[name] = compile(path.read_bytes(), str(path), "exec", dont_inherit=True, optimize=0)
    return code


def compare(folder, theirs, data):
    """same.py's main(), with the counts kept for the verdict."""
    mine = sources(folder)
    exact = [n for n in theirs if n in mine and shape(theirs[n], True) == shape(mine[n], True)]
    moved = [n for n in theirs if n in mine and n not in exact and shape(theirs[n], False) == shape(mine[n], False)]
    other = [n for n in theirs if n in mine and n not in exact and n not in moved]
    print(f"{len(theirs)} modules in the program, {len(mine)} in the folder: {len(exact)} exactly the same, {len(moved)} same code on other lines, {len(other)} different")
    print("  only in the program:", sorted(set(theirs) - set(mine)), "| only in the folder:", sorted(set(mine) - set(theirs)))
    if moved:
        print("  on other lines:", sorted(moved))
    for n in sorted(other):
        a, b = functions(theirs[n]), functions(mine[n])
        print(f"  {n}: changed {[f for f in a if f in b and own(a[f]) != own(b[f])]} | only in the program {sorted(set(a) - set(b))} | only in the folder {sorted(set(b) - set(a))}")
    files = {}
    for name, content in sorted(data.items()):
        if name in NOT_KEPT:  # compare_compiled() checks it
            continue
        source = ELSEWHERE.get(name, name)
        path = folder / source
        files[name] = 'the same' if path.is_file() and path.read_bytes() == content else 'DIFFERENT' if path.is_file() else 'missing in the folder'
        print(f"  {name}: {files[name]}{'' if source == name else f' ({source})'}")
    unused = sorted(path.relative_to(folder).as_posix() for path in (folder / "dawqol").rglob("*")
                    if path.is_file() and path.suffix != ".py" and "__pycache__" not in path.parts and path.relative_to(folder).as_posix() not in data)
    if unused:
        print("  in dawqol/ but not in this program:", unused)
    return exact, files


# What's compiled from C, by its SHA-256.

def given(folder, version):
    """RELEASES.md's SHA-256 of each part compiled from C, for this version."""
    try:
        text = (folder / "RELEASES.md").read_text(encoding="utf-8")
    except OSError:
        return {}
    return {name: sha for row, name, sha in re.findall(r"^\| ([0-9.]+) \| `(dawqol/[^`|]+)` \| `([0-9a-f]{64})` \|", text, re.M) if row == version}


def bundle_list(folder):
    """The values that dawqol/monitor_bundle.py sets, read without running it."""
    found = {}
    try:
        tree = ast.parse((folder / BUNDLE_LIST).read_bytes())
    except (OSError, SyntaxError, ValueError):
        return found
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                found[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return found


def plugin_sources(folder):
    """The fingerprint of what the plugin is made of here, as tools/native/plugin.py's fingerprint() makes it: its C files and the two
    scripts that build it."""
    paths = [path for path in sorted((folder / "native" / "plugin").rglob("*")) if path.suffix in (".c", ".h")] + [folder / "tools" / "native" / name for name in ("layout.py", "plugin.py")]
    parts = [part for path in paths for part in (path.relative_to(folder).as_posix().encode(), hashlib.sha256(path.read_bytes()).digest())]
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def compare_compiled(folder, data, version):
    """Each part compiled from C against RELEASES.md's SHA-256 for this version, the plugin's files also against dawqol/monitor_bundle.py,
    and the plugin's sources here against the fingerprint that it notes. Returns what isn't as given."""
    sums, listed, wrong = given(folder, version), bundle_list(folder), []
    plugin = {f"dawqol/plugin/{name.rsplit('/', 1)[-1]}": sha for name, sha in listed.get("FILES", {}).items()}  # the spec puts each by its name
    print(f"The {len(COMPILED)} parts compiled from C, and the plugin's files, by their SHA-256:")
    for name in sorted(set(COMPILED) | set(plugin)):
        if name not in data:
            print(f"  {name}: MISSING in the program")
            wrong.append(f"{name} isn't in it")
            continue
        digest = hashlib.sha256(data[name]).hexdigest()
        against = ([("RELEASES.md", "gives", sums.get(name), f" for {version}")] if name in COMPILED else []) + \
                  ([(BUNDLE_LIST, "lists", plugin.get(name), "")] if name.startswith("dawqol/plugin/") else [])
        said = [f"{'as' if sha == digest else 'NOT as'} {where} {verb} it{when}" if sha else f"NOT in {where}{when}" for where, verb, sha, when in against]
        print(f"  {name}: {digest[:16]}... {', and '.join(said)}")
        none = [where for where, _, sha, _ in against if not sha]
        bad = [where for where, _, sha, _ in against if sha and sha != digest]
        if none:
            wrong.append(f"{' and '.join(none)} {'gives' if len(none) == 1 else 'give'} no SHA-256 of {name}{f' for {version}' if 'RELEASES.md' in none else ''}")
        if bad:
            wrong.append(f"{name} doesn't have the SHA-256 that {' and '.join(bad)} {'gives' if len(bad) == 1 else 'give'}")
    try:
        here, noted = plugin_sources(folder), listed.get("SOURCES")
    except OSError as error:
        here, noted = f"not to be made ({error})", listed.get("SOURCES")
    print(f"  the plugin's sources here (native/plugin, tools/native/layout.py and plugin.py): {'the fingerprint that' if here == noted else 'NOT the fingerprint that'} "
          f"{BUNDLE_LIST} notes, {str(noted)[:16]}...")
    if here != noted:
        wrong.append(f"the plugin's sources here aren't the ones that {BUNDLE_LIST} notes")
    return wrong


# The code that runs before dawqol's, when the program starts.

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")  # only a module's name may lead to a file


def made_from(name, kind, folder):
    """The file that a piece of the start-up code is compiled from, or None when it's none that's known here."""
    if not NAME.match(name):
        return None
    pyinstaller = Path(PyInstaller.__file__).parent
    if (kind, name) == ("s", "launcher"):
        return folder / "tools" / "launcher.py"  # this repository's: it starts dawqol
    if (kind, name) == ("s", "pyiboot01_bootstrap") or (kind == "m" and name.startswith("pyimod")):
        return pyinstaller / "loader" / f"{name}.py"  # PyInstaller's boot code
    if (kind, name) == ("m", "struct"):
        return Path(struct.__file__)  # Python's own: PyInstaller reads its archive with it before anything can be imported
    if kind == "s" and name.startswith("pyi_rth_"):  # PyInstaller's runtime hooks, its own or the contributed ones
        places = [pyinstaller / "hooks" / "rthooks"]
        try:
            import _pyinstaller_hooks_contrib
            places.append(Path(_pyinstaller_hooks_contrib.__file__).parent / "rthooks")
        except ImportError:
            pass
        return next((place / f"{name}.py" for place in places if (place / f"{name}.py").is_file()), None)
    return None


def shown(source, folder):
    """A file's place, said short."""
    for base, label in ((folder, ""), (Path(PyInstaller.__file__).parent.parent, ""), (Path(struct.__file__).parent, "Python's ")):
        try:
            return label + source.relative_to(base).as_posix()
        except ValueError:
            pass
    return str(source)


def compare_start(folder, start):
    """Each piece of the code that runs at start against the file it's made from. Returns the names of those that aren't
    exactly the same, or aren't known here."""
    print(f"{len(start)} pieces of code run when it starts, before dawqol's:")
    wrong = []
    for name, (kind, code) in start.items():
        source = made_from(name, kind, folder)
        if source is None or not source.is_file():
            print(f"  {name}: UNKNOWN, from neither this repository nor PyInstaller {PyInstaller.__version__} nor Python")
            wrong.append(name)
            continue
        mine = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0)
        same = isinstance(code, types.CodeType) and shape(code, True) == shape(mine, True)
        print(f"  {name}: {'the same as' if same else 'DIFFERENT from'} {shown(source, folder)}")
        if not same:
            wrong.append(name)
    return wrong


def version(code):
    """The __version__ that a module's code sets, read without running it, or None."""
    value = None
    for step in dis.get_instructions(code):
        if step.opname == "LOAD_CONST":
            value = step.argval
        elif step.opname in ("STORE_NAME", "STORE_GLOBAL") and step.argval == "__version__":
            return value if isinstance(value, str) else None
    return None


# The rest makes it friendly for anybody who checks a download.

USAGE = """Usage: python -I tools/verify.py <path to dawqol.exe>

Checks that the program is made of exactly the code in this repository. It only reads the program, it never starts it.
Run it from the repository's folder, with the Python and the PyInstaller that built the program: RELEASES.md says which."""


def built_with(exe):
    """(major, minor) of the Python the program was built with, from its PyInstaller cookie, or None without one."""
    data = exe.read_bytes()
    at = data.rfind(COOKIE_MAGIC)
    size = struct.calcsize(COOKIE_FORMAT)
    if at < 0 or len(data) - at < size:
        return None
    version = struct.unpack(COOKIE_FORMAT, data[at:at + size])[4]
    return divmod(version, 100) if version >= 100 else divmod(version, 10)  # PyInstaller before 4.x wrote 3.9 as 39


def released(sha256):
    """The line of RELEASES.md that gives this SHA-256, or ''."""
    try:
        text = (FOLDER / "RELEASES.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    return next((line.strip() for line in text.splitlines() if sha256 in line.lower()), "")


def main(argv):
    if len(argv) != 2 or argv[1] in ("-h", "--help"):
        print(USAGE)
        return 1
    exe = Path(argv[1])
    if not exe.is_file():
        print(f"There's no file {exe}.")
        return 1
    if not (FOLDER / "dawqol" / "__init__.py").is_file():
        print(f"There's no dawqol/ next to tools/ in {FOLDER}: run the copy of verify.py that came with the repository.")
        return 1

    wanted = built_with(exe)
    if wanted is None:
        print(f"{exe.name} isn't a whole PyInstaller program: a download that broke off, or no dawqol loader at all.")
        print("Compare its SHA-256 with RELEASES.md, or download it again from dawqol.com.")
        return 1
    running = sys.version_info[:2]
    if running != wanted:
        print(f"{exe.name} was built with Python {wanted[0]}.{wanted[1]}, and this is Python {running[0]}.{running[1]}.")
        print("Compiled code differs between Python versions, so the comparison only means something with the same one.")
        print(f"Install Python {wanted[0]}.{wanted[1]} and run this with it, on Windows: py -{wanted[0]}.{wanted[1]} -I tools/verify.py \"{exe}\"")
        return 1
    if CArchiveReader is None or not hasattr(CArchiveReader, "open_embedded_archive"):
        print("verify.py reads the program with PyInstaller 6 or newer, which this Python doesn't have.")
        print(f"Install it: {Path(sys.executable).name} -m pip install --upgrade pyinstaller")
        print("(With -I, Python ignores what pip install --user put in your user folder: install it without --user, best in a venv.)")
        return 1

    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    line = released(digest)
    print(f"{exe.name}: {exe.stat().st_size:,} bytes, SHA-256 {digest}")
    print(f"  in RELEASES.md: {line}" if line else
          "  not in this RELEASES.md. A program you built yourself never is, and neither is a release newer than this copy of the repository.")
    built = re.search(r"PyInstaller (\d+(?:\.\d+)+)", line)
    if built and built.group(1) != PyInstaller.__version__:
        print(f"RELEASES.md says PyInstaller {built.group(1)} built it, and this is PyInstaller {PyInstaller.__version__}.")
        print("PyInstaller's own start-up code is compared with the one installed here, so install that one and run this again:")
        print(f"  {Path(sys.executable).name} -m pip install pyinstaller=={built.group(1)}")
        return 1

    try:
        theirs, data, start = packed(str(exe))
        program = version(theirs["dawqol"]) if "dawqol" in theirs else None
        here = version(compile((FOLDER / "dawqol" / "__init__.py").read_bytes(), "__init__.py", "exec", dont_inherit=True, optimize=0))
        print(f"It's dawqol {program or '(no version found)'}, and this folder has the code of dawqol {here}.")
        other = bool(program and here and program != here)
        if other:
            print(f"  That's another version, so its code differs. When RELEASES.md lists {program}, get its code with git checkout v{program} and run this again.")
        print(f"Comparing its code with {FOLDER} (Python {sys.version.split()[0]}, PyInstaller {PyInstaller.__version__}):")
        exact, files = compare(FOLDER, theirs, data)
        compiled = compare_compiled(FOLDER, data, program or here)
        wrong = compare_start(FOLDER, start)
    except Exception as error:  # a damaged download, or another kind of program
        print(f"Couldn't read the code inside {exe.name}: {error}")
        print("Verdict: NOT checked. This isn't a loader verify.py can read.")
        return 1

    differ = len(theirs) - len(exact)  # moved, changed, or only in the program
    bad_files = [name for name, state in files.items() if state != "the same"]
    why = [f"it's dawqol {program}, and this folder is {here}" if other else "",
           f"{differ} of {len(theirs)} dawqol modules aren't exactly the same" if differ else "",
           f"{len(bad_files)} of {len(files)} files differ or are missing" if bad_files else "",
           "; ".join(compiled),
           "there's no dawqol code inside" if not theirs else "",
           f"{len(wrong)} of the {len(start)} pieces of code that run at start aren't the ones here" if wrong else "",
           "it doesn't start with tools/launcher.py" if "launcher" not in start else ""]
    why = [w for w in why if w]
    if not why:
        print(f"Verdict: the same. The {len(theirs)} dawqol modules, the {len(files)} files and the {len(start)} pieces of code that run at start inside {exe.name} "
              f"are exactly the ones here: tools/launcher.py from this repository, the rest from PyInstaller {PyInstaller.__version__} and Python {sys.version.split()[0]}. "
              f"Its {len(COMPILED)} parts compiled from C have the SHA-256 that RELEASES.md gives for {program or here}.")
        return 0
    print(f"Verdict: NOT the same: {'; '.join(why)}.")
    if wrong and "launcher" not in wrong and not other:
        print(f"  When only PyInstaller's pieces differ, another PyInstaller than {PyInstaller.__version__} may have built it: RELEASES.md says which one built each release.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
