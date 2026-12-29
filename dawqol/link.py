"""The live connection to dawqol.com: settings come in, what's happening here goes out.

The messages are described in api/live.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Callable, List, Optional

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from . import __version__
from .config import SITE, Config, read_config
from .engine import EngineState
from .login import USER_AGENT, tls

log = logging.getLogger(__name__)

URL = SITE.replace("http", "ws", 1) + "/live/loader"
LOGGED_OUT, NOT_APPROVED = 4401, 4403  # close codes from api/live.py
RETRY_SECONDS = (1, 2, 4, 8, 15, 30, 60)
WAITLIST_SECONDS = 60
CALM_SECONDS = 0.3  # at most this often, and then only the newest state


def proxy_for(url: str) -> dict:
    """On a Mac, and on Windows with a SOCKS proxy in its settings, the proxy that the login uses as well. websockets would take the SOCKS one
    first, and it can't use that without python-socks, which isn't in the app: the loader would stay offline. Without one, Windows has
    websockets' own choice, and nothing is passed there: proxy= only exists since websockets 15."""
    proxies = urllib.request.getproxies()
    https = proxies.get("https")
    socks = bool(https) and https.lower().startswith("socks")  # "socks5://…" as it was typed in, "socks4://…" when Windows has only a SOCKS one
    if sys.platform != "darwin" and not socks and not proxies.get("socks"):
        return {}
    if urllib.request.proxy_bypass(urllib.parse.urlsplit(url).hostname or ""):
        return {"proxy": None}
    return {"proxy": "http://" + https.split("://", 1)[-1] if socks else https}  # the login asks a SOCKS one as if it were a web proxy, too, and many are both


@dataclass(frozen=True)
class LinkState:
    kind: str  # "connecting", "online", "offline", "waitlist" or "logged out"
    name: str = ""


class Link:
    """Both callbacks run on the link's own thread. No config means: stop showing anything."""

    def __init__(
        self,
        token: str,
        config: Config,
        autostart,
        on_config: Callable[[Optional[Config]], None],
        on_state: Callable[[LinkState], None],
        url: str = URL,
        updater=None,
        keys=None,
        skins=None,
        fl_skins=None,
        telegram=None,
        downloads=None,
        folders=None,
        cleaner=None,
        permission=None,
        monitor=None,
        catcher=None,
        installs=None,
        stats=None,
    ):
        self._token = token
        self._config = config
        self._autostart = autostart
        self._on_config = on_config
        self._on_state = on_state
        self._url = url
        self._updater = updater
        if updater:
            updater.on_failure = lambda: self._call(lambda: self._changed.set())
        self._keys = keys
        if keys:
            keys.on_change = lambda: self._call(lambda: self._changed.set())
        self._skins = skins
        self._fl_skins = fl_skins
        for themes in filter(None, (skins, fl_skins)):
            themes.on_change = lambda: self._call(lambda: self._changed.set())
        self._telegram = telegram
        if telegram:
            telegram.on_change = lambda: self._call(lambda: self._changed.set())
            telegram.tell = lambda message: self._call(lambda: self._answer(message))
        self._downloads = downloads
        if downloads:
            downloads.on_change = lambda: self._call(lambda: self._songs_changed.set())
        self._folders = folders
        if folders:
            folders.on_change = lambda: self._call(lambda: self._folders_changed.set())
            folders.tell = lambda message: self._call(lambda: self._answer(message))
            folders.hurry = lambda message: self._call(lambda: self._replies.put_nowait(message))
        self._cleaner = cleaner
        if cleaner:
            cleaner.on_change = lambda: self._call(lambda: self._cleaner_changed.set())
            cleaner.tell = lambda message: self._call(lambda: self._replies.put_nowait(message))
        self._permission = permission
        self._monitor = monitor
        if monitor:
            monitor.on_change = lambda: self._call(lambda: self._changed.set())
            monitor.tell = lambda message: self._call(lambda: self._answer(message))
            monitor.hurry = lambda message: self._call(lambda: self._replies.put_nowait(message))  # Recents, to the page that asked
        self._catcher = catcher  # Catch plugin, for the Discord page
        if catcher:
            catcher.tell = lambda message: self._call(lambda: self._answer(message))
        self._installs = installs  # Your DAWs (dawqol/installs.py)
        if installs:
            installs.on_change = lambda: self._call(lambda: self._changed.set())
            installs.tell = lambda message: self._call(lambda: self._answer(message))
        self._stats = stats  # the DAW stats for the profile
        if stats:
            stats.on_change = lambda: self._call(lambda: self._stats_changed.set())
        self._answers: List[dict] = []
        self._mistakes: set = set()  # what ended a connection from in here, each logged once
        self._state = LinkState("connecting")
        self._engine = EngineState()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._logging_out = False
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), name="link", daemon=True)

    # Called from other threads

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()

    def stop(self, log_out: bool = False) -> None:
        self._logging_out = log_out
        self._call(lambda: self._stop.set())
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=4)

    def report(self, state: EngineState) -> None:
        def note():
            self._engine = state
            self._changed.set()

        self._call(note)

    def hand_over(self) -> None:
        """Somebody logged out, but Telegram can keep this connection open for minutes. The songs, the folders, the Cleaner
        and Audio Monitor are the next one's from now on, so nothing that this person's pages still ask for reaches them."""
        def leave():
            downloads, self._downloads = self._downloads, None
            if downloads:
                downloads.clear()  # also what came in until now
            self._folders = self._cleaner = self._monitor = None
            self._catcher = None
            self._installs = None  # Your DAWs too: neither this person's pages nor the next one's hear what the other asked
            self._stats = None
            self._songs_changed.set()
            self._changed.set()

        self._call(leave)

    def _call(self, action: Callable[[], None]) -> None:
        try:
            self._loop.call_soon_threadsafe(action)
        except (AttributeError, RuntimeError):
            pass  # not running

    # The link's own thread

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._changed, self._songs_changed, self._stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self._folders_changed, self._cleaner_changed = asyncio.Event(), asyncio.Event()
        self._replies: asyncio.Queue = asyncio.Queue()  # to what a page asked the Cleaner, or the File manager in a hurry
        self._stats_changed = asyncio.Event()
        self._ready.set()
        failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            result = await self._stay_connected()
            if result == LOGGED_OUT:
                self._on_config(None)
                self._show(LinkState("logged out"))
                return
            if result == NOT_APPROVED:
                self._on_config(None)
                self._show(LinkState("waitlist"))
                wait = WAITLIST_SECONDS
            else:
                failures = 0 if time.monotonic() - started > 30 else failures + 1
                wait = RETRY_SECONDS[min(failures, len(RETRY_SECONDS) - 1)]
                if not self._stop.is_set():
                    self._show(LinkState("offline", self._state.name))
            try:  # spread out, so that a server restart isn't followed by everyone at once
                await asyncio.wait_for(self._stop.wait(), wait * random.uniform(0.7, 1.3))
            except asyncio.TimeoutError:
                pass

    async def _stay_connected(self) -> Optional[int]:
        """Returns why it ended: a close code, or None when it's worth trying again."""
        try:
            async with connect(
                self._url,
                additional_headers={"Authorization": f"Bearer {self._token}"},
                user_agent_header=USER_AGENT,
                compression=None,  # dawqol.com would do that work for each part of a file that somebody drops on the File manager's page
                ssl=tls() if self._url.startswith("wss:") else None,
                open_timeout=15,
                close_timeout=2,
                **proxy_for(self._url),
            ) as socket:
                jobs = [self._receive(socket), self._send(socket), self._stop.wait()]
                if self._downloads:
                    jobs.append(self._send_songs(socket))
                if self._folders:
                    jobs.append(self._send_folders(socket))
                if self._cleaner:
                    jobs.append(self._send_cleaner(socket))
                if self._folders or self._cleaner or self._monitor:  # Recents are answers that somebody waits for too
                    jobs.append(self._send_replies(socket))
                if self._stats:
                    jobs.append(self._send_stats(socket))
                tasks = [asyncio.ensure_future(job) for job in jobs]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    if self._stop.is_set() and self._logging_out:
                        await socket.send(json.dumps({"type": "logout"}))
                        await asyncio.wait_for(socket.wait_closed(), 2)
                finally:
                    for task in tasks:
                        task.cancel()
                    for ended in await asyncio.gather(*tasks, return_exceptions=True):
                        if isinstance(ended, Exception) and repr(ended) not in self._mistakes:  # it can come again with every connection
                            self._mistakes.add(repr(ended))
                            log.error("A mistake in here ended the connection to dawqol.com", exc_info=ended)
            code = socket.close_code
        except InvalidStatus as error:
            code = {401: LOGGED_OUT, 403: NOT_APPROVED}.get(error.response.status_code)
            if code is None:
                log.info("dawqol.com answered %s", error.response.status_code)
        except Exception as error:  # offline, DNS, proxy, TLS: all mean "try again later"
            log.info("Can't reach dawqol.com (%s)", error or type(error).__name__)
            code = None
        return code if code in (LOGGED_OUT, NOT_APPROVED) else None

    async def _receive(self, socket) -> None:
        try:
            async for raw in socket:
                try:
                    self._handle(json.loads(raw))
                except Exception:
                    log.exception("Ignoring a message from dawqol.com")
        except ConnectionClosed:
            pass

    def _handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind in ("welcome", "settings"):
            lists = {name: message.get(name, getattr(self._config, name)) for name in ("plugins", "actions")}
            self._config = read_config({**message["settings"], **lists})
            self._on_config(self._config)
        if kind == "welcome":
            log.info("Connected to dawqol.com")
            self._show(LinkState("online", str(message.get("name", ""))))
            self._changed.set()
        if kind in ("welcome", "release") and self._updater and isinstance(message.get("release"), dict):
            self._updater.offer(message["release"])
        if kind in ("welcome", "skin") and self._skins and isinstance(message.get("skin"), dict):
            self._skins.offer(message["skin"])
        if kind in ("welcome", "fl_skin") and self._fl_skins and isinstance(message.get("fl_skin"), dict):
            self._fl_skins.offer(message["fl_skin"])
        if kind == "welcome" and self._telegram:
            self._telegram.offer(message.get("telegram"))
        if kind == "telegram" and self._telegram:
            self._telegram.command(message)
        if kind == "download" and self._downloads:
            self._downloads.command(message)
        if kind == "welcome" and self._folders:
            self._folders.use(message.get("person"), self._token)  # a dawqol.com from before the File manager doesn't say
        if kind == "files" and self._folders:
            self._folders.command(message)
        if kind == "welcome" and self._cleaner:
            self._cleaner.use(message.get("person"))
        if kind == "clean" and self._cleaner:
            self._cleaner.command(message)
        if kind == "welcome" and self._monitor:
            self._monitor.use(message.get("person"))  # whose Recents
            self._monitor.offer(message.get("monitor"))  # a dawqol.com from before Audio Monitor doesn't say
        if kind == "monitor" and self._monitor:
            if "do" in message:
                self._monitor.command(message)
            elif "monitor" in message:
                self._monitor.offer(message["monitor"])
        if kind == "allow" and self._permission:
            self._permission.ask(message.get("keys") is True)
        if kind == "read" and self._skins:
            self._answers.append({"type": "theme", "name": message["name"], "text": self._skins.read(message["name"])})
            self._changed.set()
        if kind == "autostart" and self._autostart.available():
            try:
                self._autostart.set_enabled(message["on"] is True)
            finally:
                self._changed.set()  # the dashboard shows what really happened
        if kind == "plugins" and self._catcher:
            self._catcher.command(message)
        if kind == "daw" and self._installs:
            self._installs.command(message)
        if kind == "welcome" and self._stats:
            self._stats.use(message.get("person"))
            self._stats.offer(message.get("stats"))
            self._stats_changed.set()  # a new connection gets all of them again
        if kind == "stats" and self._stats and "stats" in message:
            self._stats.offer(message["stats"])
            self._stats_changed.set()
            self._changed.set()  # whether it records is in the state

    def _answer(self, message: dict) -> None:
        self._answers.append(message)
        self._changed.set()

    async def _send(self, socket) -> None:
        # Where the meters were pulled before this connection: the host says it again once it knows what dawqol.com has, and maybe a newer one
        self._answers = [message for message in self._answers if message["type"] != "monitor"]
        self._changed.set()
        try:
            while True:
                await self._changed.wait()
                self._changed.clear()
                answers, self._answers = self._answers, []
                for message in (*answers, self._report()):
                    await socket.send(json.dumps(message))
                await asyncio.sleep(CALM_SECONDS)
        except ConnectionClosed:
            pass

    async def _send_songs(self, socket) -> None:
        """Apart from the rest: while a song is on its way this changes several times a second."""
        self._songs_changed.set()
        try:
            while True:
                await self._songs_changed.wait()
                self._songs_changed.clear()
                songs, got = (self._downloads.songs, self._downloads.got) if self._downloads else ([], [])
                said = json.dumps({"type": "downloads", "songs": songs, "got": got}, ensure_ascii=False)  # or a long list of Japanese songs wouldn't fit
                await socket.send(said.encode("utf-8", "replace").decode("utf-8"))
                await asyncio.sleep(CALM_SECONDS)
        except ConnectionClosed:
            pass

    async def _send_folders(self, socket) -> None:
        """What's in the File manager's locations, while a page is open that shows it."""
        try:
            while True:
                await self._folders_changed.wait()
                self._folders_changed.clear()
                overview = self._folders and self._folders.overview
                if overview:
                    await socket.send(json.dumps(overview))
                await asyncio.sleep(CALM_SECONDS)
        except ConnectionClosed:
            pass

    async def _send_cleaner(self, socket) -> None:
        """What the Cleaner found and is doing, while a page is open that shows it."""
        try:
            while True:
                await self._cleaner_changed.wait()
                self._cleaner_changed.clear()
                overview = self._cleaner and self._cleaner.overview
                if overview:
                    await socket.send(json.dumps(overview))
                await asyncio.sleep(CALM_SECONDS)
        except ConnectionClosed:
            pass

    async def _send_replies(self, socket) -> None:
        """Without a pause: somebody waits for each of them, and a list takes several questions in a row."""
        try:
            while True:
                await socket.send(json.dumps(await self._replies.get()))
        except ConnectionClosed:
            pass

    async def _send_stats(self, socket) -> None:
        """The DAW stats: once the welcome said whose they are and what may go, all of them, and after that what's new."""
        everything = True
        try:
            while True:
                await self._stats_changed.wait()
                self._stats_changed.clear()
                if self._stats and self._state.kind == "online":
                    for message in self._stats.unsent(everything):
                        await socket.send(json.dumps(message))
                    everything = False
                await asyncio.sleep(CALM_SECONDS)
        except ConnectionClosed:
            pass

    def _report(self) -> dict:
        status = self._engine.status
        return {
            "type": "state",
            "version": __version__,
            "updates": bool(self._updater and self._updater.works),
            "autostart": self._autostart.is_enabled() if self._autostart.available() else None,
            "discord": self._engine.connected,
            "allowed": self._permission.has if self._permission else None,
            "shortcuts": {"blocked": self._keys.blocked, "labels": self._keys.labels, "keyboard": self._keys.hints} if self._keys else None,
            "skins": self._skins.report if self._skins else None,
            "fl_skins": self._fl_skins.report if self._fl_skins else None,
            "telegram": self._telegram.report if self._telegram else None,
            "downloads": bool(self._downloads),
            "folders": bool(self._folders),
            "cleaner": bool(self._cleaner),
            "monitor": self._monitor.overview() if self._monitor else None,
            "status": asdict(status) if status else None,
            "catch": bool(self._catcher),
            **({"daws": self._installs.report} if self._installs else {}),
            "stats": self._stats.overview() if self._stats else None,
        }

    def _show(self, state: LinkState) -> None:
        if state != self._state:
            self._state = state
            self._on_state(state)
