"""Keeps the loader up to date by itself.

dawqol.com offers a release, signed with a key that is not on the server (see server/sign.sh). So
even someone who took over the server couldn't put another program on people's computers.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from . import __version__, install
from .config import SITE
from .ed25519 import verify
from .login import USER_AGENT, tls
from .system import MAC

log = logging.getLogger(__name__)

PUBLIC_KEY = bytes.fromhex("3f99e994a003844f34b7542709f7d631e538626ad293304fe0d25f5370c5794e")
MOST_BYTES = 200_000_000
WAITS = (0, 60, 600, 3600)  # seconds before each try
TAKEOVER_SECONDS = 90
LOOK_SECONDS, MOST_WAITING = 10, 2 * 3600  # for what an update would cut off


class NotGenuine(Exception):
    pass


def signed_text(version: str, sha256: str, mac: bool = MAC) -> bytes:
    """It says what it's for, so a loader never takes the other system's for its own."""
    return f"dawqol loader{' for macOS' if mac else ''} {version} {sha256}".encode()


def is_genuine(release: dict, mac: bool = MAC) -> bool:
    try:
        signature = bytes.fromhex(release["signature"])
        return verify(PUBLIC_KEY, signed_text(release["version"], release["sha256"], mac), signature)
    except (KeyError, TypeError, ValueError):
        return False


def fetch(release: dict, token: str, target: Path) -> None:
    """Download a release. Afterwards the file is certain to be the signed one. When something goes wrong none stays: on a full disk it
    would take the last room, and then a DAW can't save."""
    if not is_genuine(release):
        raise NotGenuine
    request = urllib.request.Request(
        f"{SITE}/connect/loader", headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
    digest, size = hashlib.sha256(), 0
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=30, context=tls()) as reply, open(target, "wb") as file:
            while chunk := reply.read(1 << 16):
                size += len(chunk)
                if size > MOST_BYTES:
                    break
                digest.update(chunk)
                file.write(chunk)
        if size > MOST_BYTES or digest.hexdigest() != release["sha256"]:
            raise OSError("the download is damaged")
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass  # another program holds it, and what went wrong before is what counts
        raise


class Updater:
    """works says whether updates arrive by themselves. If not, the dashboard offers the download."""

    def __init__(self, token: str, working: Callable[[], bool] = lambda: False):
        """working() says whether something goes on that an update would cut off, like a cleaning."""
        self.works = install.settled()
        self.on_failure: Callable[[], None] = lambda: None
        self._token, self._working = token, working
        self._given_up = ""
        self._busy = threading.Lock()

    def offer(self, release: dict) -> None:
        version = str(release.get("version"))
        if str(release.get("file")).endswith(".exe") == MAC:  # the public dawqol.com only knows Windows' ones so far, and offers them to everybody
            return
        if not install.settled() or not install.is_older(__version__, version) or version == self._given_up:
            return
        if self._busy.acquire(blocking=False):
            self.works = True
            threading.Thread(target=self._run, args=(release,), name="update", daemon=True).start()

    def _run(self, release: dict) -> None:
        try:
            if not self._replace_myself(release):
                self.works, self._given_up = False, release["version"]
                self.on_failure()
        finally:
            self._busy.release()

    def _replace_myself(self, release: dict) -> bool:
        """Normally never returns, because the new version closes this one."""
        for wait in WAITS:
            time.sleep(wait)
            try:
                fetch(release, self._token, install.UPDATE)
                for _ in range(MOST_WAITING // LOOK_SECONDS):
                    if not self._working():
                        break
                    time.sleep(LOOK_SECONDS)
                log.info("Updating to %s", release["version"])
                install.launch(install.UPDATE)
            except NotGenuine:
                log.error("The offered version %s isn't signed by dawqol, ignoring it", release.get("version"))
                return False
            except (OSError, http.client.HTTPException) as error:  # the second when an answer breaks off
                log.warning("Could not update (%s)", error)
                continue
            time.sleep(TAKEOVER_SECONDS)
            log.error("Version %s did not take over", release["version"])
            return False
        return False
