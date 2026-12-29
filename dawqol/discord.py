from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import struct
import sys
from typing import List, Optional, Sequence

from pypresence import Presence
from pypresence.exceptions import DiscordError, DiscordNotFound, InvalidID, InvalidPipe, ServerError
from pypresence.utils import get_ipc_path
from PySide6.QtCore import QTextBoundaryFinder

from .config import DISCORD_CLIENT_ID, LOGOS
from .system import MAC
from .tracker import Status

log = logging.getLogger(__name__)

MIN_UPDATE_INTERVAL = 4.0  # Discord allows 5 updates per 20 seconds
# Resend an unchanged status this often. It is the only way to notice that
# Discord was closed or restarted.
HEARTBEAT_INTERVAL = 15.0
RETRY_INTERVAL = 5.0
REFUSED_INTERVAL = 60.0  # and a status that Discord refused is tried again after this. It can have been an odd answer to a good one
# How long Discord gets to answer a new connection. For 20-30 s after a connection of the same app closed, as at every
# update, Discord takes new ones but doesn't answer them (measured 2026-12-17). Trying again every RETRY_INTERVAL works.
HANDSHAKE_SECONDS = 5.0
PIPES = r"\\?\pipe"
_NOTHING_SENT = object()


def _fit(text: str) -> str:
    """Discord rejects fields longer than 128 UTF-16 units, where most emoji are two or more. A longer text ends after a whole sign."""
    units = text.encode("utf-16-le", "surrogatepass")  # a window's title can have half an emoji in it
    if len(units) <= 2 * 128:
        return text
    signs = QTextBoundaryFinder(QTextBoundaryFinder.BoundaryType.Grapheme, text)
    signs.setPosition(127)
    end = 127 if signs.isAtBoundary() else max(signs.toPreviousBoundary(), 0)
    return units[:2 * end].decode("utf-16-le", "surrogatepass") + "…"


def _images(status: Status) -> dict:
    """The plugin's logo with the DAW's in its corner, or just the DAW's."""
    daw = {"image": LOGOS + status.icon if status.icon else None, "text": _fit(status.name)}
    if status.logo in ("", status.icon):
        return {"large_image": daw["image"], "large_text": daw["text"]}
    return {"large_image": LOGOS + status.logo, "large_text": _fit(status.plugin),
            "small_image": daw["image"], "small_text": daw["text"]}


def find_pipe(pipe: Optional[str] = None, theirs: Sequence[str] = ()) -> Optional[str]:
    """Discord's pipe, found by its name alone. pypresence opens every match twice to test it, but Discord's pipe is
    busy for about 0.1 ms after each connection, so the second test fails (Errno 22). On 2026-12-17 that went on for
    minutes: after its update to 0.8.1 the loader was 5 minutes without Discord. Connecting itself waits while the
    pipe is busy. theirs are pipes on Windows that turned out to be somebody else's."""
    if MAC:
        return _find_socket(pipe)
    if sys.platform != "win32":
        return get_ipc_path(pipe)
    start = "discord-ipc-" if pipe is None else f"discord-ipc-{pipe}"
    try:
        names = sorted(name for name in os.listdir(PIPES) if name.startswith(start))
    except OSError:
        return None
    return next((path for path in (os.path.join(PIPES, name) for name in names) if path not in theirs), None)


def _find_socket(pipe: Optional[str]) -> Optional[str]:
    """Discord's place on a Mac. pypresence stops at the first name it sees, even if that's only a file that a Discord left behind
    which was ended by force, and it doesn't find the folder when a program was started at login."""
    folders = [os.environ.get("TMPDIR")]
    try:
        folders.append(os.confstr(65537))  # _CS_DARWIN_USER_TEMP_DIR, the same folder for whoever asks
    except (OSError, ValueError):
        pass
    for folder in filter(None, dict.fromkeys(folders + ["/tmp"])):
        for number in range(10) if pipe is None else [pipe]:  # a second Discord takes the next number
            path = os.path.join(folder, f"discord-ipc-{number}")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
                test.settimeout(1)
                try:
                    test.connect(path)
                except OSError:
                    continue
            return path
    return None


class TimedPresence(Presence):
    """pypresence's Presence, except that it finds Discord's pipe with find_pipe, and that connecting gives up after
    HANDSHAKE_SECONDS. pypresence waits for Discord's answer with no limit, and the engine with it: no status and no
    DAW detection meanwhile."""

    async def handshake(self) -> None:
        """pypresence 4.6's handshake, with find_pipe, and reading Discord's answer whole even if it comes in parts."""
        path = find_pipe(self.pipe)
        if path is None:
            raise DiscordNotFound
        theirs: List[str] = []
        while True:
            try:
                await self.create_reader_writer(path)
                break
            except PermissionError:  # two people are logged in to this PC, and this is the other one's Discord
                theirs.append(path)
                path = find_pipe(self.pipe, theirs) if sys.platform == "win32" else None
                if path is None:
                    raise
        self.send_data(0, {"v": 1, "client_id": self.client_id})
        try:
            _, length = struct.unpack("<ii", await self.sock_reader.readexactly(8))
            answer = json.loads(await self.sock_reader.readexactly(length))
        except asyncio.IncompleteReadError:
            raise InvalidPipe from None  # Discord closed the connection
        if "code" in answer:
            if answer.get("message") == "Invalid Client ID":
                raise InvalidID
            raise DiscordError(answer["code"], answer.get("message", ""))

    def connect(self) -> None:
        if self.loop.is_closed():
            self.update_event_loop(asyncio.new_event_loop())
        try:
            self.loop.run_until_complete(asyncio.wait_for(self.handshake(), HANDSHAKE_SECONDS))
        except BaseException:
            self._hang_up()
            raise

    def _hang_up(self) -> None:
        """Lets go of Discord's pipe at once, so that the next try, or another app, can have it."""
        writer, self.sock_writer = self.sock_writer, None
        try:
            if writer is not None:
                writer.close()
                self.loop.run_until_complete(asyncio.sleep(0))  # the pipe closes on the loop's next turn
        except Exception:
            log.debug("Could not close Discord's pipe", exc_info=True)
        finally:
            self.loop.close()


def _new_rpc() -> Presence:
    # The pipe must open well within HANDSHAKE_SECONDS. In Python 3.9 a time limit that runs out just as the pipe
    # opens can get lost, and then the wait for Discord's answer has no limit again.
    return TimedPresence(DISCORD_CLIENT_ID, connection_timeout=3, response_timeout=5)


class DiscordPresence:
    """Mirrors the latest Status to Discord, reconnecting whenever needed."""

    def __init__(self, rpc_factory=_new_rpc):
        self._rpc_factory = rpc_factory
        self._rpc = None
        self._shown = _NOTHING_SENT
        self._refused: Optional[Status] = None  # the last one that Discord said no to. It shows nothing in its place
        self._ask_again = 0.0  # and when it's asked for that one again
        self._next_send = 0.0
        self._next_heartbeat = 0.0
        self._next_connect = 0.0
        self._told: set = set()  # problems reaching Discord, each logged once until it connects

    @property
    def connected(self) -> bool:
        return self._rpc is not None

    def show(self, status: Optional[Status], now: float) -> None:
        """Call every tick. Rapid changes collapse into the most recent one."""
        if self._rpc is None and (now < self._next_connect or not self._connect(now)):
            return
        if status == self._refused and now < self._ask_again:
            status = None
        if now < self._next_send or (status == self._shown and now < self._next_heartbeat):
            return
        try:
            if status is None:
                self._rpc.clear()
            else:
                self._rpc.update(
                    name=_fit(status.name),
                    details=_fit(status.details),
                    state=_fit(status.state) if status.state else None,
                    start=status.start,
                    **_images(status),
                )
        except Exception as error:  # pypresence leaks asyncio/OS/JSON errors
            if isinstance(error, ServerError) and status is not None:  # Discord is there, it only doesn't take this one
                problem = f"Discord refused a status ({error})"
                if problem not in self._told:
                    self._told.add(problem)
                    log.info("%s", problem)
                self._refused, self._ask_again, self._next_send = status, now + REFUSED_INTERVAL, now + MIN_UPDATE_INTERVAL
                return
            log.info("Lost connection to Discord (%s)", error or type(error).__name__)
            self._drop()
            self._next_connect = now + RETRY_INTERVAL
            return
        self._shown = status
        self._next_send = now + MIN_UPDATE_INTERVAL
        self._next_heartbeat = now + HEARTBEAT_INTERVAL

    def close(self) -> None:
        if self._rpc is not None:
            try:
                self._rpc.clear()
            except Exception:
                pass
            self._drop()

    def _connect(self, now: float) -> bool:
        try:
            rpc = self._rpc_factory()
            rpc.connect()
        except Exception as error:
            if isinstance(error, asyncio.TimeoutError):
                problem = "Discord didn't answer"
            else:
                problem = f"Can't reach Discord ({error or type(error).__name__})"
            if problem not in self._told:  # this can go on for hours
                self._told.add(problem)
                log.info("%s, trying again", problem)
            self._next_connect = now + RETRY_INTERVAL
            return False
        log.info("Connected to Discord")
        self._told.clear()
        self._rpc = rpc
        self._shown, self._refused = _NOTHING_SENT, None
        self._next_send = 0.0
        return True

    def _drop(self) -> None:
        try:
            self._rpc.close()
        except Exception:
            pass
        self._rpc = None
