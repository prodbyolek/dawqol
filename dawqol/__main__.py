from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys

from . import APP_NAME, __version__
from .autostart import BACKGROUND_FLAG
from .config import data_dir, load_config
from .install import UNINSTALL_FLAG, hold_unpacked


class ConsolePresence:
    """Stands in for Discord with --dry-run."""

    connected = False
    _shown = object()

    def show(self, status, now):
        if status != self._shown:
            self._shown = status
            lines = [status.name, status.details, status.state] if status else ["(no DAW running)"]
            print("\n  ".join(line for line in lines if line), flush=True)

    def close(self):
        pass


def dry_run() -> None:
    from .backends import get_window_lister
    from .engine import Engine

    try:
        Engine(load_config(), ConsolePresence(), get_window_lister()).run()
    except KeyboardInterrupt:
        pass


def print_windows() -> None:
    from .backends import get_window_lister
    from .daws import find_daws
    from .tracker import Tracker

    tracker = Tracker(load_config())
    daws = find_daws(get_window_lister()())
    if not daws:
        print("No DAW found.")
    for daw in daws:
        print(f"{daw.full_name} (pid {daw.pid}), project: {daw.project or '(unsaved)'}")
        for w in daw.windows:
            mark = "*" if w.focused else " "
            text, plugin = tracker.describe_window(daw, w) or ("nothing", None)
            logo = tracker.database.logo(plugin) if plugin else ""
            print(f" {mark} {w.title!r} class={w.window_class!r} -> {text} {logo}")


def _set_up_logging() -> None:
    handlers = []
    if sys.stderr is not None:  # the packaged app has no console
        handlers.append(logging.StreamHandler())
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                data_dir() / "log.txt", maxBytes=200_000, backupCount=1, encoding="utf-8"
            )
        )
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers)


def main() -> None:
    parser = argparse.ArgumentParser(prog="dawqol", description=APP_NAME)
    parser.add_argument(BACKGROUND_FLAG, action="store_true", help="start hidden in the tray")
    parser.add_argument(UNINSTALL_FLAG, action="store_true", help="remove the installed loader")
    parser.add_argument("--dry-run", action="store_true", help="print the status in the terminal")
    parser.add_argument("--windows", action="store_true", help="list detected DAW windows and exit")
    args = parser.parse_args()
    hold_unpacked()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if args.windows:
        print_windows()
    elif args.uninstall:
        from .app import run_uninstall

        code = run_uninstall()
        if code:  # nothing was removed, so the log can say why (uninstalling removes it otherwise)
            _set_up_logging()
            logging.warning("Uninstalling: the running loader didn't close, so nothing was removed")
        sys.exit(code)
    elif args.dry_run:
        dry_run()
    else:
        _set_up_logging()
        logging.info("%s %s starting", APP_NAME, __version__)
        from .app import run_app

        sys.exit(run_app(background=args.background))


if __name__ == "__main__":
    main()
