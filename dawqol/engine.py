"""Background loop connecting window detection to Discord. Knows nothing about the website."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from .backends import Window
from .config import Config
from .tracker import Status, Tracker

log = logging.getLogger(__name__)
POLL_SECONDS = 1.0


@dataclass(frozen=True)
class EngineState:
    status: Optional[Status] = None
    connected: bool = False


class Engine:
    def __init__(
        self,
        config: Optional[Config],
        presence,
        list_windows: Callable[[], List[Window]],
        on_change: Callable[[EngineState], None] = lambda state: None,
    ):
        """No config means rest: nothing is looked at or shown. on_change runs on the engine's own thread."""
        self._config = config
        self._presence = presence
        self._list_windows = list_windows
        self._on_change = on_change
        self._tracker = Tracker(config or Config())
        self._state: Optional[EngineState] = None
        self._wake = threading.Event()
        self._stopping = False
        self._thread = threading.Thread(target=self.run, name="engine", daemon=True)

    @property
    def state(self) -> EngineState:
        return self._state or EngineState()

    @property
    def resting(self) -> bool:
        return self._config is None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Clear the Discord status and finish."""
        self._stopping = True
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def configure(self, config: Optional[Config]) -> None:
        self._config = config
        self._wake.set()  # apply it now instead of on the next poll

    def run(self) -> None:
        failing = False
        try:
            while not self._stopping:
                try:
                    self.tick(time.monotonic())
                    failing = False
                except Exception:
                    # One odd window must not end the session. Log it once.
                    if not failing:
                        log.exception("Detection failed, will keep trying")
                    failing = True
                self._wake.wait(POLL_SECONDS)
                self._wake.clear()
        finally:
            self._presence.close()

    def tick(self, now: float) -> None:
        config = self._config
        if config is None:
            self._presence.close()
            status = None
        else:
            if config is not self._tracker.config:
                self._tracker.configure(config)
            status = self._tracker.update(self._list_windows(), now)
            self._presence.show(status if config.share_on_discord else None, now)

        state = EngineState(status, self._presence.connected)
        if state != self._state:
            self._state = state
            self._on_change(state)
