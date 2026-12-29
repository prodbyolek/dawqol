from __future__ import annotations

import argparse
import contextlib
import json
import logging
import logging.handlers
import sys
import traceback

from . import APP_NAME, __version__
from .autostart import BACKGROUND_FLAG
from .config import data_dir, load_config
from .install import AGAIN_FLAG, QUIET_FLAG, UNINSTALL_FLAG, hold_unpacked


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


def run_monitor(pipe: str) -> int:
    try:
        from .monitor_app import run

        return run(pipe)
    except Exception:  # or a packed loader shows a box about it, in the middle of somebody's session
        with contextlib.suppress(OSError):
            data_dir().mkdir(parents=True, exist_ok=True)
            (data_dir() / "monitor-crash.txt").write_text(traceback.format_exc(), encoding="utf-8")  # its next start puts it into its log
        return 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="dawqol", description=APP_NAME)
    parser.add_argument(BACKGROUND_FLAG, action="store_true", help="start hidden in the tray")
    parser.add_argument(UNINSTALL_FLAG, action="store_true", help="remove the installed loader")
    parser.add_argument(QUIET_FLAG, action="store_true", help="with that: ask nothing")
    parser.add_argument(AGAIN_FLAG, action="store_true", help="take over from the loader that's running, even when it's as new")
    parser.add_argument("--allowed", action="store_true", help="say what this Mac's owner allowed and exit")
    parser.add_argument("--report", action="store_true", help="write down what this Mac says about its DAWs and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the status in the terminal")
    parser.add_argument("--windows", action="store_true", help="list detected DAW windows and exit")
    parser.add_argument("--monitor", metavar="PIPE", help=argparse.SUPPRESS)  # Audio Monitor's own process: the loader starts it
    parser.add_argument("--measure", metavar="FILE", help=argparse.SUPPRESS)  # the Export check's, one file: dawqol/monitor_exports.py
    args = parser.parse_args()
    hold_unpacked()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if args.windows:
        print_windows()
    elif args.allowed:
        from .backends.mac import allowed

        print(allowed())
    elif args.report:
        from .backends.report_macos import run

        run()
    elif args.uninstall:
        from .app import run_uninstall

        code = run_uninstall(args.quiet)
        if code:  # nothing was removed, so the log can say why (uninstalling removes it otherwise)
            _set_up_logging()
            logging.warning("Uninstalling: the running loader didn't close, so nothing was removed")
        sys.exit(code)
    elif args.dry_run:
        dry_run()
    elif args.monitor:
        sys.exit(run_monitor(args.monitor))
    elif args.measure:
        from .monitor_exports import measured

        line, code = measured(args.measure)
        print(json.dumps(line))  # one line, which the loader reads
        sys.exit(code)
    else:
        _set_up_logging()
        logging.info("%s %s starting", APP_NAME, __version__)
        from .app import run_app

        sys.exit(run_app(background=args.background, again=args.again))


if __name__ == "__main__":
    main()
