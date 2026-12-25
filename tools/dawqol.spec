# Build with: python -m PyInstaller tools/dawqol.spec
# Windows gives dist/dawqol.exe, macOS gives dist/dawqol.app
import sys
from pathlib import Path

root = Path(SPECPATH).parent
sys.path.insert(0, str(root))
from dawqol import APP_NAME, __version__

mac = sys.platform == "darwin"
a = Analysis(
    [str(root / "tools" / "launcher.py")],
    pathex=[str(root)],
    datas=[(str(root / "dawqol" / name), "dawqol") for name in ("plugins.json", "logos.json", "shortcuts.json", "icon.png", "login.png")],
    hiddenimports=["dawqol.backends.macos"] if mac else ["dawqol.backends.windows", "dawqol.backends.keys_windows", "dawqol.backends.live_windows", "dawqol.backends.fl_windows"],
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
        icon=str(root / "tools" / "icon.ico"),
    )
