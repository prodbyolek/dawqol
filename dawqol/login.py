"""Log in through the browser, the way RFC 8252 describes it for desktop apps.

The loader listens on this computer only and opens dawqol.com. After the Discord login and a click
on Connect, the browser comes back here with a one-time code, which only this loader can use.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import platform
import secrets
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from . import __version__
from .config import SITE

log = logging.getLogger(__name__)
GIVE_UP_SECONDS = 600
USER_AGENT = f"dawqol/{__version__}"


def tls() -> Optional[ssl.SSLContext]:
    """Trust what the computer trusts, plus the usual authorities that a fresh Windows can miss."""
    if not SITE.startswith("https://"):
        return None
    import certifi

    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return context


def computer_name() -> str:
    return platform.node().split(".")[0] or "My computer"


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows that would let another program share the port


class Login:
    """One attempt. done(token, problem) is called once, on another thread."""

    def __init__(self, done: Callable[[Optional[str], str], None]):
        self._done = done
        self._verifier = secrets.token_urlsafe(48)
        self._state = secrets.token_urlsafe(24)
        self._answer: Optional[dict] = None
        self._finished = threading.Event()
        self._server = _Server(("127.0.0.1", 0), self._handler())
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest()).rstrip(b"=").decode()
        self.url = f"{SITE}/connect?" + urllib.parse.urlencode({
            "port": self._server.server_port, "state": self._state,
            "challenge": challenge, "name": computer_name(),
        })

    def start(self) -> None:
        threading.Thread(target=self._server.serve_forever, name="login-server", daemon=True).start()
        threading.Thread(target=self._run, name="login", daemon=True).start()

    def cancel(self) -> None:
        self._finished.set()

    def _run(self) -> None:
        answered = self._finished.wait(GIVE_UP_SECONDS)
        self._server.shutdown()
        self._server.server_close()
        if not answered:
            self._done(None, "That took too long. Try again.")
        elif not self._answer or "code" not in self._answer:
            self._done(None, "")  # cancelled, nothing to explain
        else:
            self._done(*self._exchange(self._answer["code"]))

    def _exchange(self, code: str):
        form = urllib.parse.urlencode({"code": code, "verifier": self._verifier}).encode()
        request = urllib.request.Request(f"{SITE}/connect/token", form, {"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=15, context=tls()) as reply:
                return str(json.load(reply)["token"]), ""
        except urllib.error.HTTPError as error:
            log.warning("dawqol.com refused the login (%s)", error.code)
            return None, "That login expired. Try again."
        except (OSError, ValueError, KeyError) as error:
            log.warning("Could not finish the login (%s)", error)
            return None, "dawqol.com isn't answering. Check your internet and try again."

    def _handler(login):
        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                answer = dict(urllib.parse.parse_qsl(url.query))
                given = answer.get("state", "").encode()
                if url.path != "/" or login._answer or not secrets.compare_digest(given, login._state.encode()):
                    self.send_error(404)
                    return
                login._answer = answer
                self.send_response(302)
                self.send_header("Location", f"{SITE}/app")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                login._finished.set()

            def log_message(self, *args):
                pass  # would write the code into the log

        return Handler
