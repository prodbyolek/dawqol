# On Windows tools/pack.py builds the library for the meters and then this, into dist/dawqol.exe.
# On macOS: python -m PyInstaller tools/dawqol.spec, into dist/dawqol.app. (tools/mac/build.py makes the Mac's loader on Windows)
import sys
from pathlib import Path

root = Path(SPECPATH).parent
sys.path.insert(0, str(root))
from dawqol import APP_NAME, __version__

mac = sys.platform == "darwin"
# What Audio Monitor's meters read: the site has the list of them too, and tools/native/make.py builds the library
meters = {"api/meters.json": "dawqol", "dawqol/fonts": "dawqol/fonts"}
if not mac:
    meters.update({"build/native/dqm.dll": "dawqol", "site/monitor/notices.txt": "dawqol"})
    # The plugin "dawqol Monitor" as it's kept, each file by its name, where dawqol/monitor_plugin.py looks. tools/pack.py checks it first
    kept = root / "native" / "plugin" / "kept" / "dawqol Monitor.vst3" / "Contents"
    meters.update({str((kept / "Resources" / "moduleinfo.json").relative_to(root)): "dawqol/plugin", str((kept / "x86_64-win" / "dawqol Monitor.vst3").relative_to(root)): "dawqol/plugin"})
a = Analysis(
    [str(root / "tools" / "launcher.py")],
    pathex=[str(root)],
    datas=[(str(root / "dawqol" / name), "dawqol") for name in ("plugins.json", "logos.json", "shortcuts.json", "helpers.json", "icon.ico" if sys.platform == "win32" else "icon.png", "login.png")]
    + [(str(root / path), to) for path, to in meters.items()],
    hiddenimports=["dawqol.backends.macos"] if mac else ["dawqol.backends.windows", "dawqol.backends.keys_windows", "dawqol.backends.live_windows", "dawqol.backends.fl_windows", "dawqol.backends.monitor_windows",
                                                                    "dawqol.backends.monitor_plugin_windows"],
    excludes=["tkinter", "unittest", "pydoc", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtPdf"],
)

# Qt parts this app never loads; they would triple the download.
UNUSED = ("opengl32sw", "qt6qml", "qt6quick", "qt6pdf", "qt6virtualkeyboard", "qpdf", "/translations/", "/tls/")


def keep(entry):
    name = "/" + entry[0].replace("\\", "/").lower()
    return not any(part in name for part in UNUSED)


a.binaries = [entry for entry in a.binaries if keep(entry)]
a.datas = [entry for entry in a.datas if keep(entry)]
pyz = PYZ(a.pure)

if mac:
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name=APP_NAME, console=False)
    app = BUNDLE(
        COLLECT(exe, a.binaries, a.datas, name=APP_NAME),
        name=f"{APP_NAME}.app",
        bundle_identifier="com.dawqol.app",
        version=__version__,
        info_plist={"LSUIElement": True, "NSHighResolutionCapable": True},
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        name=APP_NAME,
        console=False,
        upx=False,
        icon=str(root / "dawqol" / "icon.ico"),
    )
