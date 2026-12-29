"""Log in through the browser, the way RFC 8252 describes it for desktop apps.

The loader listens on this computer only and opens dawqol.com. After the Discord login and a click
on Connect, the browser comes back here with a one-time code, which only this loader can use.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import platform
import secrets
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterator, Optional

import certifi

from . import __version__
from .config import SITE
from .system import MAC

log = logging.getLogger(__name__)
GIVE_UP_SECONDS = 600
STAY_SECONDS = 10  # after the answer: a double click on Connect brings the browser here twice
USER_AGENT = f"dawqol/{__version__}{' (macOS)' if MAC else ''}"  # so that dawqol.com knows which updates it needs (api/store.py)

# Read once: the packed loader has this file in %TEMP%, and other programs empty that while it runs
AUTHORITIES = Path(certifi.where()).read_text("ascii", "ignore")


def tls() -> Optional[ssl.SSLContext]:
    """Trust what the computer trusts, plus the usual authorities that a fresh Windows can miss."""
    if not SITE.startswith("https://"):
        return None
    return trusting()


def trusting() -> ssl.SSLContext:
    """What the computer trusts, plus certifi's authorities. Python on a Mac only reads a fixed list of Apple's, not the keychain, where a virus
    scanner or a company's network puts the authority that it signs every page with. truststore asks macOS itself, as Python on Windows does."""
    context = None
    if sys.platform == "darwin":
        try:
            import truststore

            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except Exception as error:  # not there, or macOS's own part of it can't be loaded
            log.warning("Can't ask macOS which authorities it trusts (%s)", error)
    context = context or ssl.create_default_context()
    context.load_verify_locations(cadata=AUTHORITIES)
    return context


@contextmanager
def whole() -> Iterator[None]:
    """Around a request: an answer that breaks off or makes no sense counts as no internet. By itself it isn't an OSError."""
    try:
        yield
    except http.client.HTTPException as error:
        raise ConnectionError(repr(error)) from error


def computer_name() -> str:
    """On a Mac the name in System Settings › General › About. Its network name can be "Mac" or a number that the network gave it."""
    if sys.platform == "darwin":
        try:
            said = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
            name = said.stdout.decode("utf-8", "replace").strip()
            if said.returncode == 0 and name:
                return name
        except (OSError, subprocess.SubprocessError):
            pass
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
        self._first = threading.Lock()
        self._finished = threading.Event()
        self._cancelled = threading.Event()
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
        self._cancelled.set()
        self._finished.set()

    def _run(self) -> None:
        answered = self._finished.wait(GIVE_UP_SECONDS)
        answer = self._answer
        if answer:
            threading.Thread(target=self._finish, args=(answer,), name="login-finish", daemon=True).start()
            self._cancelled.wait(STAY_SECONDS)
        self._server.shutdown()
        self._server.server_close()
        if not answer:
            self._done(None, "" if answered else "That took too long. Try again.")

    def _finish(self, answer: dict) -> None:
        if "code" in answer:
            self._done(*self._exchange(answer["code"]))
        else:
            self._done(None, "")  # cancelled, nothing to explain

    def _exchange(self, code: str):
        form = urllib.parse.urlencode({"code": code, "verifier": self._verifier}).encode()
        request = urllib.request.Request(f"{SITE}/connect/token", form, {"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=15, context=tls()) as reply:
                return str(json.load(reply)["token"]), ""
        except urllib.error.HTTPError as error:
            log.warning("dawqol.com refused the login (%s)", error.code)
            return None, "That login expired. Try again."
        except (OSError, http.client.HTTPException, ValueError, KeyError) as error:
            log.warning("Could not finish the login (%s)", error)
            return None, "dawqol.com isn't answering. Check your internet and try again."

    def _handler(login):
        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                answer = dict(urllib.parse.parse_qsl(url.query))
                given = answer.get("state", "").encode()
                if url.path != "/" or not secrets.compare_digest(given, login._state.encode()):
                    self.send_error(404)
                    return
                with login._first:
                    login._answer = login._answer or answer
                login._finished.set()
                self.send_response(302)
                self.send_header("Location", f"{SITE}/app")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass  # would write the code into the log

        return Handler
