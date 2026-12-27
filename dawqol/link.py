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
        self._answers: List[dict] = []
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

    def _call(self, action: Callable[[], None]) -> None:
        try:
            self._loop.call_soon_threadsafe(action)
        except (AttributeError, RuntimeError):
            pass  # not running

    # The link's own thread

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._changed, self._stop = asyncio.Event(), asyncio.Event()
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
                ssl=tls() if self._url.startswith("wss:") else None,
                open_timeout=15,
                close_timeout=2,
                **proxy_for(self._url),
            ) as socket:
                tasks = [asyncio.ensure_future(job) for job in (self._receive(socket), self._send(socket), self._stop.wait())]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    if self._stop.is_set() and self._logging_out:
                        await socket.send(json.dumps({"type": "logout"}))
                        await asyncio.wait_for(socket.wait_closed(), 2)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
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
        if kind == "read" and self._skins:
            self._answers.append({"type": "theme", "name": message["name"], "text": self._skins.read(message["name"])})
            self._changed.set()
        if kind == "autostart" and self._autostart.available():
            try:
                self._autostart.set_enabled(message["on"] is True)
            finally:
                self._changed.set()  # the dashboard shows what really happened

    def _answer(self, message: dict) -> None:
        self._answers.append(message)
        self._changed.set()

    async def _send(self, socket) -> None:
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

    def _report(self) -> dict:
        status = self._engine.status
        return {
            "type": "state",
            "version": __version__,
            "updates": bool(self._updater and self._updater.works),
            "autostart": self._autostart.is_enabled() if self._autostart.available() else None,
            "discord": self._engine.connected,
            "shortcuts": {"blocked": self._keys.blocked, "labels": self._keys.labels} if self._keys else None,
            "skins": self._skins.report if self._skins else None,
            "fl_skins": self._fl_skins.report if self._fl_skins else None,
            "telegram": self._telegram.report if self._telegram else None,
            "status": asdict(status) if status else None,
        }

    def _show(self, state: LinkState) -> None:
        if state != self._state:
            self._state = state
            self._on_state(state)
