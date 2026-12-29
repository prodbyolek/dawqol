"""Settings. They're changed on dawqol.com; this computer keeps a copy for when it's offline."""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Optional

from . import APP_NAME
from .plugins import PluginDatabase

log = logging.getLogger(__name__)

# Both can be changed for development, see tools/dev_server.py.
SITE = os.environ.get("DAWQOL_SITE", "https://dawqol.com")
_HOME = os.environ.get("DAWQOL_HOME")

# Another install folder, for testing. Such a copy never touches what Windows knows about the real loader.
TEST_INSTALL = os.environ.get("DAWQOL_INSTALL")
REGISTRY = r"Software\dawqol-test" if TEST_INSTALL else r"Software\Microsoft\Windows\CurrentVersion"

# The project's own Discord application, shared by every user. It is public
# (Discord sends it to anyone viewing a profile).
DISCORD_CLIENT_ID = "1582523326599798836"
# Discord fetches the logos itself, so this is always the real site.
LOGOS = "https://dawqol.com/logos/"


@dataclass(frozen=True)
class Config:
    share_on_discord: bool = True
    show_project_name: bool = True
    # Show plugins that aren't in the plugin list as "Tweaking <name>"
    show_unknown_plugins: bool = True
    # Keep showing a plugin this long after you click back into the DAW
    hold_seconds: float = 20.0
    # Plugin name -> category from the plugin list, e.g. {"VINE": "synth"}
    custom_plugins: Dict[str, str] = field(default_factory=dict)
    shortcuts_on: bool = True
    # DAW -> keys -> action, e.g. {"live": {"KeyH": "octave-up"}}, see shortcuts.py
    shortcuts: Dict[str, Any] = field(default_factory=dict)
    # Whether FL's "Typing keyboard to piano keyboard" is on
    fl_typing_keyboard: bool = True
    # The plugin and action lists from dawqol.com. Empty means the built-in ones.
    plugins: Dict[str, Any] = field(default_factory=dict)
    actions: Dict[str, Any] = field(default_factory=dict)
    # Audio Monitor's own keys, {"show": "Ctrl+Alt+KeyM"}. The loader sets them from Audio Monitor's settings (monitor_host.py), the server's
    # settings never do
    monitor_shortcuts: Dict[str, str] = field(default_factory=dict)


OWN = ("monitor_shortcuts",)  # what read_config never takes from the server or the file


def data_dir() -> Path:
    if _HOME:
        return Path(_HOME)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path.home() / ".dawqol"


def config_path() -> Path:
    return data_dir() / "config.json"


def read_config(data: Any) -> Config:
    """Keep the settings that make sense, and the defaults for everything else."""
    if not isinstance(data, dict):
        return Config()
    defaults, valid = asdict(Config()), {}
    for f in fields(Config):
        if f.name in OWN:
            continue
        expected = (int, float) if f.name == "hold_seconds" else type(defaults[f.name])
        if isinstance(data.get(f.name), expected):
            valid[f.name] = data[f.name]
    if valid.get("plugins"):
        try:
            PluginDatabase(data=valid["plugins"])
        except Exception:
            log.warning("Ignoring an unusable plugin list")
            del valid["plugins"]
    return Config(**valid)


def load_config(path: Optional[Path] = None, otherwise: Optional[Config] = Config()) -> Optional[Config]:
    """A missing or damaged file means defaults, or what's given for that, never a crash."""
    path = path or config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return read_config(data) if isinstance(data, dict) else otherwise
    except FileNotFoundError:
        return otherwise
    except (OSError, ValueError) as error:
        log.warning("Ignoring unreadable settings in %s (%s)", path, error)
        return otherwise


def forget_config(path: Optional[Path] = None) -> None:
    """Somebody else may have logged in. The file stays, without settings: it tells that this computer had a login before (Loader.start)."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("null", encoding="utf-8")


def save_config(config: Config, path: Optional[Path] = None) -> None:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(config), indent=2), encoding="utf-8")
    put_on_disk(temporary)
    temporary.replace(path)


def put_on_disk(path: Path) -> None:
    """For a new file before it takes an old one's place: else a power cut right after that can leave an empty one. Waits for the disk."""
    with open(path, "r+b") as file:
        os.fsync(file.fileno())
