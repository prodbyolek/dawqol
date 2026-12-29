"""Send's Telegram: messages go out from the person's own Telegram account, so this loader sends them.

Linking: the page asks over the live connection (link.py, api/live.py), with a one-time code from dawqol.com. This
logs in to Telegram with a QR code that the person scans with Telegram on their phone. Accounts with a password get
the numbers that prove it: the page does that maths, so the password never leaves the browser. The login is kept
here, encrypted like the dawqol login (keep.py), and goes nowhere else. dawqol.com takes the link when the code comes
back with it.

Sending: dawqol.com works out what each coming run says (telegram_work() in api/sender.py). This puts those
messages on Telegram's own schedule ahead of time, so they go out at their time even while the computer is off, and
puts them right when a run changes. Runs that waited for this computer go out as soon as it's on. Files come from
dawqol.com, and each one uploads to Telegram once, however many chats get it. What was done goes back to dawqol.com,
which keeps track of it for the Telegram account. Until dawqol.com has heard, it waits in a file and goes first the
next time: otherwise the same message would go out twice. When dawqol.com answers that Telegram isn't linked here any
more, the look ends there, and the next one takes back what dawqol.com lists.

Each message is noted in a file before it goes to Telegram, until its result is written (_tried()). When Telegram's
answer doesn't come, the same request again finds out what became of the message, without reading the chat: Telegram
says which one it is when it has it, and takes it when it doesn't.

This computer also notes what it put on Telegram's schedule (the ledger, see _noted()), for when dawqol.com can't say
what to take back.

Logging out of dawqol from the tray, or uninstalling, takes back what dawqol put on Telegram's schedule and logs out
of Telegram too (leave()). A look that's running stops first, at its next upload part. When the dawqol login ended
without a word first (the computer removed on the dashboard, the account deleted), what the ledger noted is taken back
before logging out of Telegram (use("")). When Telegram can't be reached just then, or the time or quitting cuts it
short, the Telegram login and the ledger stay, and that's done at the next look, or the next start (see _end_kept()). The
dawqol login that ended stays with them, because it's the one that tells dawqol.com what was taken back.

Everything Telegram happens on this module's own thread, in its own asyncio loop.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import mimetypes
import os
import platform
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import __version__
from .config import SITE, data_dir, put_on_disk
from .keep import forget_secret, load_secret, save_secret

log = logging.getLogger(__name__)
logging.getLogger("telethon").setLevel(logging.WARNING)  # it tells every reconnect

EVERY = 60  # seconds between looks at what dawqol.com wants, besides the nudges from the page
LINK_MINUTES = 10  # how long a QR code keeps being renewed while nobody scans it
QR_SECONDS = 25  # how long each QR code is waited on: Telegram's last about 30 s, whatever this computer's clock says
SOON = 15  # seconds: a message due sooner than this waits and goes out at its time instead of being scheduled
REPLACE_MARGIN = 60  # seconds: a change this close to its time is left undone, the version on the schedule goes out
TRY_MARGIN = 30  # seconds: until this close to its time, a message whose answer didn't come is asked for again on the schedule
OUT_SECONDS = 120  # seconds after its time: what was on Telegram's schedule has surely gone out by then (it takes 2 to 11)
TRY_SECONDS = 3 * 86400  # how long after its time that stays noted: dawqol.com asks for a message that waits for two days
TEXT_LIMIT, CAPTION_LIMIT = 4096, 1024  # characters in a message, and under files
CHECK_EVERY = 600  # seconds: with nothing to do, the login is checked this often, so an end from the phone shows soon
ASK_SECONDS = 60  # the longest wait for one answer from Telegram: a request lost in a reconnect mustn't hold all up
SLOWEST = 50_000  # bytes a second: how slow an upload may be before it counts as stuck
DOCUMENT_HOURS = 6  # an uploaded file is named again for this long, then uploaded afresh: Telegram's names run out
END_SECONDS = 8  # of the time leaving has, kept for logging out of Telegram at the end
SEND_SECONDS = 2 * ASK_SECONDS  # the longest one message's requests to Telegram take together: stop() waits for its result
# The longest stop() takes: a message on its way, then taking back its version before (or its first parts when it was
# cut), then logging out when leaving. dawqol/app.py waits for it when taking over.
STOP_SECONDS = SEND_SECONDS + ASK_SECONDS + END_SECONDS + 10
SECRET = "telegram"
BEFORE = "telegram-before"  # the dawqol login that ended, while its Telegram login is still here (see _end_kept)
LATER_SECONDS = 3600  # the longest ending a Telegram login takes when nothing waits for it: taking back may need the whole chat list
# Only for tests on Telegram's test servers: "dc:address:port", e.g. 2:149.154.167.40:443
TEST_DC = os.environ.get("DAWQOL_TELEGRAM_DC", "")
GONE = "That chat isn’t in your Telegram any more, or you can’t write there"


class Telegram:
    """Called from other threads: start(), stop(), use(), offer(), command(), leave(). Reports through on_change and
    tell."""

    def __init__(self, request: Optional[Callable[..., dict]] = None, fetch: Optional[Callable[[dict, Path], None]] = None):
        self.on_change: Callable[[], None] = lambda: None  # the report changed
        self.tell: Callable[[dict], None] = lambda message: None  # something for the page, through the live connection
        self._request = request or self._http
        self._fetch = fetch or self._download
        self._token = ""
        self._keys: Optional[dict] = None
        self._client = None
        self._kept = False  # a Telegram login is kept on this computer, open just now or not
        self._checked = 0.0  # when Telegram last answered this login (monotonic)
        self._asked, self._stale = 0.0, False  # when this look asked dawqol.com (monotonic), and whether the sends changed since
        self._offset: Optional[float] = None  # from the monotonic clock to the time, once it was told, see _clock()
        self._account = ""
        self._account_id: Optional[int] = None
        self._busy = False
        self._problem = ""
        self._linking: Optional[asyncio.Task] = None
        self._leave_task: Optional[asyncio.Task] = None  # leaving, or ending a login, under way (_begin)
        self._end_state: Optional[dict] = None  # see _ending(), read from its file when first needed
        self._end_read = False
        self._answer: Optional[asyncio.Future] = None  # the page's proof of the password
        self._documents: Dict[str, tuple] = {}  # file ref -> (what Telegram has for it, when it was uploaded)
        self._tries: Optional[List[dict]] = None  # see _tried(), read from its file when first needed
        self._unreported: Optional[List[dict]] = None  # [{"account", "result"}], read from its file when first needed
        self._ledger: Optional[Dict[str, Dict[str, dict]]] = None  # see _noted(), read from its file when first needed
        self._lost_unsaid = False  # Telegram ended the login, and dawqol.com hasn't heard yet
        self._dialogs_loaded = False
        self._stopping = threading.Event()  # stop() was called: a look stops before its next upload or send
        self._idle = threading.Event()  # no message is on its way to Telegram without its result written (see stop())
        self._idle.set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), name="telegram", daemon=True)

    @property
    def report(self) -> dict:
        return {"ready": bool(self._keys), "linked": self._client is not None or self._kept, "busy": self._busy,
                "account": self._account, "problem": self._problem}

    # Called from other threads

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()

    def stop(self) -> None:
        """Quitting: a look that's running stops before its next upload part or send. A message already on its way
        to Telegram gets its result written first, or the next start would have to ask for it again, and the version
        before of a changed one is taken back, or both would go out. Leaving that's under way, or ending a login, gets a
        few seconds to finish, and otherwise the next start does the rest (see _end_kept)."""
        self._stopping.set()
        self._call(lambda: self._stop.set())
        self._idle.wait(SEND_SECONDS + ASK_SECONDS + 2)
        if self._thread.is_alive():
            self._thread.join(timeout=END_SECONDS + 8)

    def use(self, token: str) -> None:
        """The dawqol login it asks dawqol.com with. Empty: that login ended without a word first (removed on the
        dashboard, the account deleted), so Telegram is logged out too, after taking back what the ledger noted. A
        look that's running stops first, at its next upload part or send."""
        def change():
            before, self._token = self._token, token
            if token:
                self._wake.set()
            else:
                if self._linking:
                    self._linking.cancel()
                if self._ending() is None and (self._client or self._kept or load_secret(SECRET)):
                    self._end({"drop": [], "account": None, "noted": True, "kept": False})  # first, in case this process ends
                    keep_before(before)
                self._begin(self._logged_out())

        self._call(change)

    def offer(self, keys: object) -> None:
        """dawqol's app keys for Telegram, from the live connection's welcome."""
        found = app_keys(keys)
        if found:
            def change():
                self._keys = found
                self._wake.set()
                self.on_change()

            self._call(change)

    def command(self, message: dict) -> None:
        """What the page asked for: link, password, cancel, chats or sync."""
        self._call(lambda: self._obey(message))

    def leave(self, token: str, wait: float = 20, last: bool = False) -> None:
        """Before this computer's dawqol login ends (logging out from the tray, uninstalling): takes back what dawqol
        put on Telegram's schedule, then logs out of Telegram. A look that's running stops first, at its next upload
        part. Waits for that, at most wait seconds. When Telegram can't be reached, or the time or quitting cuts it
        short, the rest is done later (see _end_kept). Not with last, uninstalling: then Telegram is logged out a few
        seconds before the wait ends, however far taking back got. token is empty when the dawqol login is gone already:
        then dawqol.com can't be asked."""
        finished = threading.Event()
        until = time.monotonic() + max(1.0, wait - 3)

        def begin():
            self._token = ""
            if self._linking:
                self._linking.cancel()
            self._begin(self._leave(token, until, last)).add_done_callback(lambda done: finished.set())

        if self._call(begin):
            finished.wait(wait)

    def _call(self, action: Callable[[], None]) -> bool:
        try:
            self._loop.call_soon_threadsafe(action)
            return True
        except (AttributeError, RuntimeError):
            return False  # not running

    # Its own thread

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop, self._wake, self._lock = asyncio.Event(), asyncio.Event(), asyncio.Lock()
        self._ready.set()
        waiting = asyncio.ensure_future(self._stop.wait())
        while not self._stop.is_set():
            self._wake.clear()
            if self._leave_task and not self._leave_task.done():
                pass  # leaving, or ending a login, goes first: it wakes this once it's over
            elif self._ending() is not None:  # a dawqol login ended while Telegram couldn't be reached: its Telegram login ends now
                self._begin(self._end_later())
            elif self._token and self._keys:
                try:
                    await self._look()
                except Exception:  # whatever it was, this thread keeps going and the next look tries again
                    log.exception("Telegram: a look went wrong")
            woken = asyncio.ensure_future(self._wake.wait())
            await asyncio.wait([woken, waiting], timeout=EVERY / 4 if self._unsure() else EVERY, return_when=asyncio.FIRST_COMPLETED)
            woken.cancel()
        if self._leave_task and not self._leave_task.done():  # quitting while leaving: it gets a few seconds (_within)
            await asyncio.wait([self._leave_task], timeout=END_SECONDS + 4)
        if self._client:
            await quietly(self._client.disconnect())

    def _start(self, job) -> None:
        task = asyncio.ensure_future(job)
        task.add_done_callback(lambda done: done.cancelled() or not done.exception() or log.error(
            "Telegram: %s", done.exception(), exc_info=done.exception()))

    def _begin(self, job) -> asyncio.Task:
        """Leaving, or ending a login, after any that's under way: tracked, so quitting waits for it a little (_run)."""
        before = self._leave_task if self._leave_task and not self._leave_task.done() else None

        async def after():
            try:
                if before:
                    await asyncio.wait([before])
            except BaseException:
                job.close()
                raise
            await job

        self._leave_task = asyncio.ensure_future(after())
        self._leave_task.add_done_callback(lambda done: done.cancelled() or not done.exception() or log.error(
            "Telegram: %s", done.exception(), exc_info=done.exception()))
        return self._leave_task

    def _obey(self, message: dict) -> None:
        do = message.get("do")
        if do == "link":
            if self._linking:
                self._linking.cancel()
            nonce = message.get("nonce")
            self._linking = asyncio.ensure_future(self._link(nonce if isinstance(nonce, str) else ""))
        elif do == "password" and self._answer and not self._answer.done() and isinstance(message.get("srp"), dict):
            self._answer.set_result(message["srp"])
        elif do == "cancel" and self._linking:
            self._linking.cancel()
        elif do == "chats":
            self._start(self._chats())
        elif do == "sync":
            self._stale = True  # a look that's running asks again before its next message (_old)
            self._wake.set()

    def _show(self, busy: Optional[bool] = None, problem: Optional[str] = None) -> None:
        changed = (busy is not None and busy != self._busy) or (problem is not None and problem != self._problem)
        self._busy = self._busy if busy is None else busy
        self._problem = self._problem if problem is None else problem
        if changed:
            self.on_change()

    def _new_client(self, session: str = "", updates: bool = False):
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(
            StringSession(session), self._keys["api_id"], self._keys["api_hash"],
            device_model="dawqol loader", system_version=f"{platform.system()} {platform.release()}".strip(),
            app_version=__version__, lang_code="en", system_lang_code="en",
            receive_updates=updates,  # only the QR login needs them
            catch_up=False, flood_sleep_threshold=60, connection_retries=3, retry_delay=2, request_retries=3,
        )
        if TEST_DC and not session:
            number, address, port = TEST_DC.split(":")
            client.session.set_dc(int(number), address, int(port))
        return client

    async def _tg(self, request, seconds: float = ASK_SECONDS):
        """One request to Telegram, with a limit: one lost in a reconnect would otherwise never be answered."""
        return await asyncio.wait_for(self._client(request), seconds)

    async def _look(self) -> None:
        """Opens the saved Telegram login when there is one, then does what dawqol.com wants. Not while the Telegram
        login of a dawqol login that ended is still here (_ending()): that's ended first."""
        if self._ending() is not None:
            return
        if self._lost_unsaid:
            await self._say_lost()
        if self._linking:
            return
        async with self._lock:
            if self._client and not self._client.is_connected():  # Telethon gave up reconnecting, or Telegram ended it
                log.info("Telegram: the connection dropped, opening the login again")
                client, self._client = self._client, None
                await quietly(client.disconnect())
            if not self._client:
                saved = load_secret(SECRET)
                if bool(saved) != self._kept:  # the page counts it as linked while it opens, which can take a minute
                    self._kept = bool(saved)
                    self.on_change()
                if saved:
                    await self._open_kept(saved)
            if not self._client and self._token and self._waiting():  # what dawqol.com didn't hear goes also without Telegram
                await self._report([], self._token)
        if self._client and not self._linking:
            await self._sync()

    async def _open(self, session: str) -> None:
        from telethon import errors

        client = self._new_client(session)
        try:
            await asyncio.wait_for(client.connect(), ASK_SECONDS)
            if not await asyncio.wait_for(client.is_user_authorized(), ASK_SECONDS):
                raise errors.AuthKeyUnregisteredError(None)
            me = await asyncio.wait_for(client.get_me(), ASK_SECONDS)
            if me is None:  # ended just now, as Telethon says it here
                raise errors.AuthKeyUnregisteredError(None)
            await quietly(self._ask_time(client))  # without an answer, the login is as good
        except ended():
            await quietly(client.disconnect())
            await self._lost()
            return
        except (OSError, ConnectionError, asyncio.TimeoutError, ValueError, errors.RPCError) as error:
            await quietly(client.disconnect())  # Telegram away or in trouble: again at the next look
            log.info("Telegram: can't reach it (%s)", says(error) if isinstance(error, errors.RPCError) else error or type(error).__name__)
            self._show(problem="Can’t reach Telegram from this computer")
            return
        self._client, self._account, self._account_id, self._dialogs_loaded, self._kept = client, display(me), me.id, False, True
        self._checked = time.monotonic()
        self._show(problem="")
        self.on_change()
        log.info("Telegram: logged in")

    async def _open_kept(self, saved: bytes) -> None:
        """The kept login, opened with dawqol's app keys: the live connection's, or else those kept with it, for when
        the dawqol login ended before the live connection said them (removed while this computer was off)."""
        session, keys = kept_login(saved)
        self._keys = self._keys or keys
        if self._keys:
            await self._open(session)
            if self._client and not keys:  # kept before 0.9.0: kept again with the keys, for a start without the welcome
                save_secret(SECRET, kept_secret(session, self._keys))

    # Linking

    async def _link(self, nonce: str = "") -> None:
        """QR codes until one is scanned, the password when the account has one, then the login is kept here."""
        from telethon import errors

        try:
            if not self._keys:
                return self.tell(answer("failed", why="Telegram isn’t switched on at dawqol.com yet"))
            if self._ending():  # the Telegram login of the dawqol login before isn't ended yet: its kept login would go
                self._wake.set()
                return self.tell(answer("failed", why="This computer is still logging out of the Telegram account it had before. "
                                                      "Try again in a minute."))
            async with self._lock:  # kept but not open just now: the new login would take its place, and nothing could end it
                saved = None if self._client else load_secret(SECRET)
                if saved:
                    await self._open_kept(saved)
            if self._client:  # linked here already, or still waiting to clean up after an unlink elsewhere
                await self._sync()
                if self._client:
                    return self.tell(answer("linked"))
            if self._ending() or load_secret(SECRET):  # it couldn't be opened, or not logged out
                return self.tell(answer("failed", why="Telegram can’t be reached from this computer right now"))
            client, made = self._new_client(updates=True), []
            ready = client._on_login

            async def on_login(user):
                """Telethon's last step once Telegram made the login, also in its own QRLogin.wait(): it readies the
                client, which closes next, so here it's best effort. Until the login is kept, it's ended again."""
                made.append(user)
                await quietly(ready(user), ASK_SECONDS)
                return user

            client._on_login = on_login
            try:
                await asyncio.wait_for(client.connect(), ASK_SECONDS)
                qr, until = await asyncio.wait_for(client.qr_login(), ASK_SECONDS), time.monotonic() + LINK_MINUTES * 60
                user = None
                while user is None:
                    self.tell(answer("qr", url=qr.url, expires=int(qr.expires.timestamp())))
                    try:
                        # Telethon asks Telegram for the login once it's scanned, without a limit of its own
                        user = await asyncio.wait_for(qr.wait(timeout=QR_SECONDS), QR_SECONDS + 2 * ASK_SECONDS)
                    except asyncio.TimeoutError:
                        if time.monotonic() > until:
                            return self.tell(answer("failed", why="The code wasn’t scanned. Start again when you’re ready."))
                        user = await self._renew(client, qr)
                    except errors.SessionPasswordNeededError:
                        user = await self._password(client)
                session = client.session.save()
                try:
                    save_secret(SECRET, kept_secret(session, self._keys))
                except OSError as error:
                    log.info("Telegram: couldn't keep the login (%s)", error)
                    return self.tell(answer("failed", why="This computer couldn’t keep the Telegram login. Try again."))
                made.clear()  # this computer's login now
                self._end(None)  # should the file of one that ended before still be there: the next start would end this one
            finally:
                if made:  # Telegram made a login that isn't kept here: ended again, or it would stay on the account
                    await quietly(client.log_out(), ASK_SECONDS)
                await quietly(client.disconnect())
            async with self._lock:  # not while a look is halfway through
                if self._client:  # an older login, opened meanwhile
                    older, self._client = self._client, None
                    await quietly(older.disconnect())
                await self._open(session)
            if not self._client:
                return self.tell(answer("failed", why="Telegram logged in, but this computer couldn’t keep the login"))
            account = {"id": user.id, "name": self._account, "username": getattr(user, "username", "") or ""}
            for wait in (0, 2, 5, 15, 30):  # dawqol.com has to know, or its next look would undo the link
                await asyncio.sleep(wait)
                try:
                    await self._ask("POST", "/connect/telegram", {"account": account, "nonce": nonce})
                    self._lost_unsaid = False  # a login that ended before is no news now: this link is newer
                    break
                except urllib.error.HTTPError as error:
                    if error.code < 500:  # the code ran out, or linking was started again since
                        await self._log_out()
                        return self.tell(answer("failed", why="This linking ran out. Start again from the page."))
                    log.info("Telegram: dawqol.com didn't take the link yet (%s)", error)
                except (OSError, ValueError) as error:
                    log.info("Telegram: dawqol.com didn't take the link yet (%s)", error)
            else:
                await self._log_out()
                return self.tell(answer("failed", why="dawqol.com couldn’t be reached. Try again."))
            log.info("Telegram: linked")
            self.tell(answer("linked"))
            self._wake.set()
        except asyncio.CancelledError:
            self.tell(answer("cancelled"))
            raise
        except PasswordLate:
            self.tell(answer("failed", why="The password didn’t come in time. Start again when you’re ready."))
        except asyncio.TimeoutError:
            self.tell(answer("failed", why="Telegram didn’t answer in time. Start again when you’re ready."))
        except errors.FloodError as error:  # after a few wrong passwords Telegram pauses the tries, often for hours
            seconds = getattr(error, "seconds", None) or 60
            log.info("Telegram: linking paused for %s s (%s)", seconds, says(error))
            self.tell(answer("failed", why=f"Too many tries for now. Telegram asks you to wait {wait_words(seconds)} before trying again."))
        except errors.RPCError as error:
            log.info("Telegram: linking stopped (%s)", says(error))
            self.tell(answer("failed", why=f"Telegram said no ({says(error)}). Try again."))
        except (OSError, ConnectionError) as error:
            log.info("Telegram: linking stopped (%s)", error or type(error).__name__)
            self.tell(answer("failed", why="Telegram can’t be reached from this computer right now"))
        except Exception:  # whatever else, the page mustn't wait for ever
            log.exception("Telegram: linking stopped")
            self.tell(answer("failed", why="Linking stopped halfway. Try again."))
        finally:
            if self._linking is asyncio.current_task():
                self._linking = None
            self._answer = None

    async def _renew(self, client, qr):
        """A new QR code once the last one ran out. The phone may have taken the last one just then: Telegram then
        answers with the login itself, maybe after a move to the account's own data centre, which this takes like
        Telethon's own QRLogin.wait() does, or it asks for the password. The user once logged in, None for a new code."""
        from telethon import errors, functions, types

        try:
            await asyncio.wait_for(qr.recreate(), ASK_SECONDS)
            given = getattr(qr, "_resp", None)  # where QRLogin keeps Telegram's answer
            if isinstance(given, types.auth.LoginTokenMigrateTo):
                await asyncio.wait_for(client._switch_dc(given.dc_id), ASK_SECONDS)
                given = await asyncio.wait_for(client(functions.auth.ImportLoginTokenRequest(given.token)), ASK_SECONDS)
                if not isinstance(given, types.auth.LoginTokenSuccess):
                    raise TypeError(f"Telegram's answer to a moved login: {type(given).__name__}")
        except errors.SessionPasswordNeededError:
            return await self._password(client)
        if not isinstance(given, types.auth.LoginTokenSuccess):
            return None
        return await client._on_login(given.authorization.user)  # as in QRLogin.wait(): best effort, see _link

    async def _password(self, client):
        """Two-step verification: Telegram's numbers go to the page, its proof comes back (SRP, see site/srp.js)."""
        from telethon import errors, functions, types

        why = ""
        for _ in range(5):
            asked = await asyncio.wait_for(client(functions.account.GetPasswordRequest()), ASK_SECONDS)
            algo = asked.current_algo
            if not isinstance(algo, types.PasswordKdfAlgoSHA256SHA256PBKDF2HMACSHA512iter100000SHA256ModPow):
                raise errors.RPCError(None, "PASSWORD_KIND_UNKNOWN")
            self._answer = self._loop.create_future()
            self.tell(answer("password", hint=asked.hint or "", why=why, srp={  # the id stays here: 64 bits, too many for JavaScript
                "g": algo.g, "p": b64(algo.p), "salt1": b64(algo.salt1), "salt2": b64(algo.salt2), "B": b64(asked.srp_B)}))
            try:
                given = await asyncio.wait_for(self._answer, LINK_MINUTES * 60)
            except asyncio.TimeoutError:
                raise PasswordLate() from None
            try:
                proof = types.InputCheckPasswordSRP(asked.srp_id, base64.b64decode(given["A"]), base64.b64decode(given["M1"]))
                result = await asyncio.wait_for(client(functions.auth.CheckPasswordRequest(proof)), ASK_SECONDS)
            except (errors.PasswordHashInvalidError, errors.SrpIdInvalidError, errors.SrpPasswordChangedError, KeyError, ValueError) as error:
                log.info("Telegram: the password check didn't pass (%s)", type(error).__name__)
                why = "That isn’t the password. Try again."
                continue
            return await client._on_login(result.user)  # what Telethon's own sign_in(password=...) does next: see _link
        raise errors.RPCError(None, "PASSWORD_TRIES")

    async def _lost(self) -> None:
        """Telegram ended the login, maybe from the phone: dawqol.com shows it, and the page offers to link again."""
        log.info("Telegram: the login was ended")
        client, self._client, self._account, self._account_id, self._kept = self._client, None, "", None, False
        forget_secret(SECRET)
        self._forget_noted()
        self._documents.clear()
        if client:
            await quietly(client.disconnect())
        self._show(problem="")
        self.on_change()
        self._lost_unsaid = bool(self._token)  # without a dawqol login there's nobody to tell
        if self._lost_unsaid:
            await self._say_lost()

    async def _say_lost(self) -> None:
        """Tells dawqol.com that Telegram ended the login, at every look until it has heard."""
        try:
            await self._ask("POST", "/connect/telegram", {"lost": True})
        except urllib.error.HTTPError as error:
            if error.code >= 500:
                return
        except (OSError, ValueError):
            return
        self._lost_unsaid = False  # heard, or Telegram isn't linked here as far as it knows

    async def _log_out(self) -> None:
        async with self._lock:
            await self._end_login()

    async def _logged_out(self) -> None:
        """use(""): the dawqol login ended without a word first (removed on the dashboard, the account deleted), so
        dawqol.com can't say what to take back any more, and it handed out again what this computer put on Telegram's
        schedule. Telegram still works, though: what the ledger noted is taken back, then Telegram is logged out
        (_end_kept). Apart from what was taken back, what dawqol.com didn't hear goes, or another login would bring it."""
        async with self._lock:
            await self._end_kept(time.monotonic() + LATER_SECONDS)

    async def _end_later(self) -> None:
        """A dawqol login ended while Telegram or dawqol.com couldn't be reached, maybe before this start: its Telegram
        login is ended now (_end_kept)."""
        async with self._lock:
            if self._ending() is not None:
                await self._end_kept(time.monotonic() + LATER_SECONDS)

    async def _end_login(self, seconds: float = ASK_SECONDS) -> None:
        """Logs out of Telegram and forgets the login, with what the ledger noted. Runs with the lock, so no look is
        halfway through. Waits at most seconds (and at least one) for Telegram."""
        until = time.monotonic() + max(1.0, seconds)
        client = self._drop_login()
        if client:
            log.info("Telegram: logging out")
            try:
                if not await asyncio.wait_for(client.log_out(), max(1.0, min(seconds, ASK_SECONDS))):
                    log.info("Telegram: couldn't log out there")  # the login stays listed there until it's ended by hand
            except Exception as error:
                log.info("Telegram: couldn't log out there (%s)", type(error).__name__)
            await quietly(client.disconnect(), min(10.0, max(1.0, until - time.monotonic())))
        self._show(busy=False, problem="")
        self.on_change()

    def _drop_login(self):
        """Forgets the Telegram login here, with what the ledger noted and what was on its way: none of that can be taken
        back from here any more. The client it had, to log out with."""
        client, self._client, self._account, self._account_id, self._kept = self._client, None, "", None, False
        forget_secret(SECRET)
        self._forget_noted()
        self._tries = []
        self._keep_tries()
        self._documents.clear()
        return client

    async def _leave(self, token: str, until: float, last: bool = False) -> None:
        """See leave(): with the dawqol login that's about to end, because the one it had is gone already. until
        (monotonic) is when its time is up."""
        ask = self._ending() is None  # a login that ended before has its own word on what goes, not this one
        if ask and (self._client or self._kept or load_secret(SECRET)):  # first, in case this process ends halfway:
            self._end({"drop": [], "account": None, "noted": False, "kept": True})  # until dawqol.com says more
            keep_before(token)
        async with self._lock:
            until = max(until, time.monotonic() + END_SECONDS + 4)  # a look held it till now: what's noted still goes
            if ask and token:
                if self._client or load_secret(SECRET):
                    if not await self._softly(self._hand_back(token), until - END_SECONDS) and not last:
                        return await self._put_off()
                else:  # no Telegram login here: only what dawqol.com hasn't heard yet
                    await self._softly(self._report([], token), until)
            await self._end_kept(until, token if ask else "", last)

    async def _hand_back(self, token: str) -> None:
        """Leaving's part with dawqol.com: first what it hasn't heard, so its list of what to take back is whole, then
        that list, kept with the ending for _end_kept. When this dawqol login is gone already (401), removing the
        computer handed out again what it put on Telegram's schedule, so all it noted goes; also when dawqol.com
        gives no list but hears what's taken back. When it can't be reached, it still counts on what it heard as on
        the schedule: only what it never heard goes, and it says what went (the ending as _leave began it)."""
        heard = await self._report([], token)
        reply, account = await self._leaving(token), self._account_id
        if reply is None:
            if heard is not None and await self._hearing(token):
                self._end({"drop": [], "account": None, "noted": True, "kept": False})
            return
        if not reply.get("ended") and not self._client:  # Telegram isn't open (yet): uninstalling, or just started
            self._end({"drop": listed(reply.get("drop")), "account": account, "noted": False, "kept": False})  # whatever comes now
            self._keys = self._keys or app_keys(reply.get("telegram"))
            saved = load_secret(SECRET)
            if saved:
                await self._open_kept(saved)
            if self._account_id is not None:  # now it can say which account, also when it isn't the linked one
                again = await self._leaving(token)
                if again is not None:
                    reply, account = again, self._account_id
        if reply.get("ended"):
            self._end({"drop": [], "account": None, "noted": True, "kept": False})
        else:  # dawqol.com let go: what it listed, and what it never heard
            self._end({"drop": listed(reply.get("drop")), "account": account, "noted": False, "kept": False})

    async def _within(self, job, until: float):
        """One part of ending a login, with the time it has until then: Cut when that runs out. Quitting (stop()) leaves
        it a few seconds, which mostly are enough. Its result, or what it raised."""
        task, quitting = asyncio.ensure_future(job), asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait([task, quitting], timeout=max(0.0, until - time.monotonic()), return_when=asyncio.FIRST_COMPLETED)
            if not task.done() and quitting.done():
                await asyncio.wait([task], timeout=max(0.0, min(END_SECONDS / 2, until - time.monotonic())))
            if not task.done():
                log.info("Telegram: %s", "quitting cut it short" if quitting.done() else "it ran out of time")
                task.cancel()
                await asyncio.wait([task])
                raise Cut()
            return task.result()
        finally:
            quitting.cancel()
            task.cancel()  # also when ending itself is cancelled: nothing of it carries on

    async def _softly(self, job, until: float) -> bool:
        """_within, for a part whose trouble only means less gets done. Whether it wasn't cut short."""
        try:
            await self._within(job, until)
        except Cut:
            return False
        except Exception as error:
            log.info("Telegram: stopped halfway (%s)", type(error).__name__)
        return True

    async def _hearing(self, token: str) -> bool:
        """Whether dawqol.com hears what's done on Telegram just now, so what's taken back won't count as still on the
        schedule there. Also when this dawqol login is gone (401): removing the computer handed that out again."""
        try:
            await self._ask("POST", "/connect/telegram/done", {"account": self._account_id, "results": []}, token)
        except urllib.error.HTTPError as error:
            log.info("Telegram: dawqol.com doesn't hear just now (%s)", error)
            return error.code == 401
        except (OSError, ValueError) as error:
            log.info("Telegram: dawqol.com doesn't hear just now (%s)", error)
            return False
        return True

    async def _leaving(self, token: str) -> Optional[dict]:
        """Tells dawqol.com that Telegram is leaving this computer: what to take back, and dawqol's app keys. None
        when it didn't answer, {"ended": True} when this dawqol login is gone already (401)."""
        try:
            reply = await self._ask("POST", "/connect/telegram/leave", {"account": self._account_id}, token)
        except urllib.error.HTTPError as error:
            log.info("Telegram: dawqol.com turned down logging out (%s)", error)
            return {"drop": [], "ended": True} if error.code == 401 else None
        except (OSError, ValueError) as error:
            log.info("Telegram: dawqol.com didn't answer before logging out (%s)", error)
            return None
        return reply if isinstance(reply, dict) else None

    async def _end_kept(self, until: float, token: str = "", last: bool = False) -> None:
        """Ends the Telegram login of a dawqol login that ended (_ending()): takes back what's to go, then logs out of
        Telegram, by until (monotonic). Then the login, the ledger and what dawqol.com didn't hear go from here (_over).
        When Telegram can't be reached, or the time (this computer may have slept meanwhile) or quitting cuts it short,
        all of that stays for the next try (_run). Except when last: uninstalling has none, so Telegram is logged out
        however far taking back got. token: the dawqol login that's ending, to tell dawqol.com what was taken back. A
        later try has the one kept with the ending, and also asks dawqol.com what to take back when it couldn't say
        before."""
        from telethon import errors

        ending = self._ending() or {"drop": [], "account": None, "noted": True, "kept": False}
        later, token = not token, token or (load_secret(BEFORE) or b"").decode()
        if not self._client:
            saved = load_secret(SECRET)
            if saved:
                try:
                    await self._within(self._open_kept(saved), until - END_SECONDS)
                except Exception as error:  # cut short, or something odd: like Telegram away
                    log.info("Telegram: couldn't open the login to end it (%s)", type(error).__name__)
            if not self._client:  # nothing kept (any more: ended at Telegram, see _lost), or it can't be opened now
                return await (self._over(token, until, last) if last or not load_secret(SECRET) else self._put_off())
        if later and token and ending["kept"] and not ending["noted"]:
            if not await self._softly(self._hand_back(token), until - END_SECONDS) and not last:
                return await self._put_off()
            ending = self._ending() or ending
        reached = True
        try:
            await self._within(self._take_all(ending), until - END_SECONDS)
            reached = await self._within(self._settle([]), until - END_SECONDS)
        except Cut:
            reached = False
        except ended():
            log.info("Telegram: the login was ended")
        except Exception as error:  # what stays on the schedule can still be deleted in Telegram
            log.info("Telegram: couldn't take everything back (%s)", says(error) if isinstance(error, errors.RPCError) else type(error).__name__)
            reached = not unreachable(error)
        if token:  # dawqol.com hears what is off the schedule now, while there's time
            await self._softly(self._report([], token), until - END_SECONDS)
        if not reached and not last:
            return await self._put_off()
        left = until - time.monotonic()
        if await self._sign_off(min(left, END_SECONDS) if self._stopping.is_set() else left) or last:
            await self._over(token, until, last)
        else:
            await self._put_off()

    async def _over(self, token: str, until: float, last: bool) -> None:
        """Telegram is logged out, so ending the login is over, once dawqol.com has heard what was taken back: until then
        its runs would say that went out. So the ending stays for that, and the next look or start tells it (_run)."""
        def unsaid() -> bool:
            return any(item["result"].get("state") == "gone" for item in self._waiting())

        if token and unsaid():
            await self._softly(self._report([], token, over=True), until)
            if unsaid() and not last:
                client = self._drop_login()
                if client:
                    await quietly(client.disconnect())
                self._end({"drop": [], "account": None, "noted": False, "kept": False})
                keep_before(token)
                self._show(busy=False, problem="")
                return self.on_change()
        await self._ended()

    async def _take_all(self, ending: dict) -> None:
        """Ending's taking back: what dawqol.com listed, and what this computer noted, or what dawqol.com never heard
        (see _ending()). Each chat's is written as gone once it is, so a later try doesn't ask again, and dawqol.com
        hears it."""
        if ending["account"] not in (None, self._account_id):  # listed for another account: not this login's to take back
            ending["drop"] = []
        own = self._own() if ending["noted"] else self._unheard(ending["kept"])
        for peer, group in by_chat(merged(ending["drop"] + own)):
            self._queue(await self._take_back(peer, group))
            ending["drop"] = [item for item in ending["drop"] if item["peer"] != peer]
            if self._ending() is not None:
                self._end(ending)

    async def _sign_off(self, seconds: float) -> bool:
        """Logs out of Telegram, waiting at most seconds (and at least one). Whether that's settled: logged out, turned
        down (then dawqol's session stays listed in Telegram until it's ended there), or ended already. Not when
        Telegram couldn't be reached: then the login stays kept here, to try again."""
        from telethon import functions

        client = self._client
        if not client:
            return True
        until = time.monotonic() + max(1.0, seconds)
        log.info("Telegram: logging out")
        try:  # not with Telethon's log_out(): that takes any answer for settled, also a wait or Telegram's own trouble
            await asyncio.wait_for(client(functions.auth.LogOutRequest()), max(1.0, min(seconds, ASK_SECONDS)))
            return True
        except ended():
            return True
        except Exception as error:
            log.info("Telegram: couldn't log out there (%s)", type(error).__name__)
            return not unreachable(error)
        finally:
            await quietly(client.disconnect(), min(10.0, max(1.0, until - time.monotonic())))

    async def _ended(self) -> None:
        """Ending a login is over: the Telegram login, the ledger and what dawqol.com didn't hear go from here, and
        looks go on, for the dawqol login there is now."""
        client = self._drop_login()
        if client:
            await quietly(client.disconnect())
        self._forget_unheard()
        if self._ending() is not None:
            self._end(None)
            forget_secret(BEFORE)
            self._wake.set()
        self._show(busy=False, problem="")
        self.on_change()

    async def _put_off(self) -> None:
        """Telegram can't be reached just now, or the time is up, or the loader is quitting: the login, the ledger and what
        dawqol.com didn't hear stay with the ending, and the next look or start goes on from there (_run)."""
        client, self._client, self._account, self._account_id, self._kept = self._client, None, "", None, False
        if client:
            await quietly(client.disconnect())
        self._documents.clear()
        log.info("Telegram: logging out later, once Telegram can be reached")
        self._show(busy=False, problem="This computer is still logging out of the Telegram account it had before")
        self.on_change()

    def _ending(self) -> Optional[dict]:
        """A dawqol login that ended, whose Telegram login is still here, or that dawqol.com hasn't heard from yet (_over):
        kept in a file, so the next look, or the next start after Telegram couldn't be reached or this process ended,
        ends it (_end_kept). Also a Telegram login that was unlinked on the page. {"drop": what dawqol.com listed to take
        back, "account": the account that's for (None: the kept login's), "noted": all this computer noted goes
        (dawqol.com handed it out again), "kept": dawqol.com still counts on what it heard, so of a change only the
        version before goes, see _unheard()}. None when there's none."""
        if not self._end_read:
            self._end_read = True
            try:
                found = json.loads((data_dir() / "telegram-ending.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                found = None
            self._end_state = {"drop": listed(found.get("drop")), "account": found["account"] if type(found.get("account")) is int else None,
                               "noted": found.get("noted") is True, "kept": found.get("kept") is not False} if isinstance(found, dict) else None
        return self._end_state

    def _end(self, ending: Optional[dict]) -> None:
        """Keeps the ending in its file, or deletes it (None) once it's over. Uninstalling deletes these two too
        (install.uninstall)."""
        self._end_state, self._end_read = ending, True
        path, temporary = data_dir() / "telegram-ending.json", data_dir() / "telegram-ending.tmp"
        try:
            if ending is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(ending), encoding="utf-8")
                put_on_disk(temporary)
                temporary.replace(path)
        except OSError as error:
            log.warning("Telegram: couldn't keep what's left of logging out (%s)", error)

    # Chats to pick from

    async def _chats(self) -> None:
        from telethon import types, utils

        if not self._client:  # kept but not open: the connection dropped, or Telegram can't be reached just now
            why = "Telegram isn’t open on this computer right now. Try again in a minute." if self._kept else "Link Telegram first"
            return self.tell(answer("chats", chats=[], why=why))
        try:
            me = await asyncio.wait_for(self._client.get_me(), ASK_SECONDS)
            dialogs = await asyncio.wait_for(self._client.get_dialogs(limit=400), ASK_SECONDS * 2)
        except ended():
            await self._lost()
            return self.tell(answer("chats", chats=[], why="Telegram ended dawqol’s login. Link it again under Accounts."))
        except Exception as error:
            log.info("Telegram: no chats (%s)", type(error).__name__)
            return self.tell(answer("chats", chats=[], why="Telegram didn’t answer. Try again."))
        chats = [{"peer": str(utils.get_peer_id(me)), "name": "Saved Messages", "kind": "you", "detail": ""}]
        for dialog in dialogs:
            entity, kind = dialog.entity, None
            if isinstance(entity, types.User) and not (entity.is_self or entity.bot or entity.deleted or entity.support):
                kind = "person"
            elif isinstance(entity, types.Chat) and not (entity.left or entity.deactivated or entity.migrated_to):
                kind = "group"
            elif isinstance(entity, types.Channel) and not entity.left:
                if entity.megagroup or entity.gigagroup:
                    kind = "group"
                elif entity.creator or (entity.admin_rights and entity.admin_rights.post_messages):
                    kind = "channel"
            if kind:
                username = getattr(entity, "username", None)  # tells apart chats with the same name
                chats.append({"peer": str(dialog.id), "name": dialog.name or "?", "kind": kind, "detail": f"@{username}"[:60] if username else ""})
        self.tell(answer("chats", chats=chats))

    # Sending

    async def _sync(self) -> None:
        """Makes Telegram match what dawqol.com wants. Stops at the first sign that it's not the time (offline, a
        Telegram wait, dawqol.com not hearing, Telegram linked elsewhere now), and does the rest at its next look.
        Leaving and quitting cut it short (see _going)."""
        from telethon import errors

        async with self._lock:
            token = self._token  # the dawqol login this look is for
            if not self._client or not token:
                return
            if not await self._report([], token):  # what didn't get there last time goes first, or it would go out twice
                return
            self._stale, self._asked = False, time.monotonic()
            try:
                work = await self._list(token)
            except (OSError, ValueError) as error:
                log.info("Telegram: dawqol.com didn't answer (%s)", error)
                return
            if not self._client:
                return
            if work.get("linked"):
                self._keep_handed(work.get("messages", []))
            else:
                self._keep_listed(work.get("drop", []))
            try:
                heard = await self._drops(work.get("drop", []), token)
                if heard is None or self._cut(token):  # dawqol.com hears what was taken back first, at the next look
                    return
                if not work.get("linked"):  # unlinked on the page, or linked on another computer
                    self._end({"drop": [], "account": None, "noted": False, "kept": False})  # in case Telegram can't be reached
                    return await self._end_kept(time.monotonic() + ASK_SECONDS, token)
                if not heard:  # Telegram is linked elsewhere now
                    return
                await self._settle(work.get("messages", []), token)
                for message in work.get("messages", []):
                    if self._cut(token) or self._old():  # leaving or quitting: leave(), or the next start, does the rest
                        break
                    self._show(busy=True)
                    try:
                        result = await self._carry_out(message, token)
                        if result:
                            replaces = message.get("replaces") if result["state"] == "scheduled" else None
                            self._queue([result], replaces)  # kept from here on, even if this process ends right now
                            if replaces:  # also when quitting: stop() waits for this too, or both versions would go out
                                await self._replaced(message, token)
                    finally:
                        self._idle.set()  # see stop()
                    if result and not await self._report([], token):  # not heard, or Telegram is linked elsewhere now
                        break
                if work.get("messages") or work.get("drop"):
                    self._checked = time.monotonic()
                elif time.monotonic() - self._checked > CHECK_EVERY:  # nothing to do: is the login still there?
                    if await asyncio.wait_for(self._client.get_me(), ASK_SECONDS) is None:  # ended, as Telethon says it here
                        return await self._lost()
                    self._checked = time.monotonic()
                self._show(problem="")
            except ended():
                await self._lost()
            except Elsewhere:  # a file dawqol.com only hands to the computer with Telegram linked
                log.info("Telegram: dawqol.com says Telegram is linked on another computer now")
                self._wake.set()  # the next look takes back what dawqol.com lists, then logs out of Telegram
            except errors.FloodError as error:  # flood and upload waits
                seconds = getattr(error, "seconds", None) or 60
                log.info("Telegram: asked to wait %s s (%s)", seconds, says(error))
                self._show(problem=f"Telegram asked dawqol to wait {wait_words(seconds)} before sending more")
            except errors.RPCError as error:  # Telegram's own trouble
                log.info("Telegram: stopped for now (%s)", says(error))
            except asyncio.TimeoutError:
                log.info("Telegram: no answer in time, again at the next look")
            except (OSError, ConnectionError, ValueError) as error:
                log.info("Telegram: stopped for now (%s)", error or type(error).__name__)
            finally:
                self._show(busy=False)
                for file in self._downloads():
                    shutil.rmtree(file, ignore_errors=True)

    async def _list(self, token: str) -> dict:
        """What dawqol.com wants done on Telegram. It also says what time it is."""
        asked = time.monotonic()
        work = await self._ask("GET", f"/connect/telegram?account={self._account_id}", token=token)
        if type(work.get("now")) is int:
            self._clock(asked, work["now"])
        return work

    def _clock(self, asked: float, now: float) -> None:
        """dawqol.com or Telegram said what time it is, in whole seconds: its clock was read somewhere between the question
        (asked, by the monotonic clock) and this moment. As far as this computer's clock may be right by that, it counts."""
        heard = time.monotonic()
        self._offset = max(now - heard, min(time.time() - heard, now + 1 - asked))

    async def _ask_time(self, client) -> None:
        """Telegram's clock, when the login opens: without a dawqol login, dawqol.com doesn't say what time it is."""
        from telethon import functions

        asked = time.monotonic()
        self._clock(asked, (await client(functions.help.GetConfigRequest())).date.timestamp())

    def _now(self) -> float:
        """The time. This computer's clock may be wrong, or be set right in the middle of a look, and by that messages would
        go out early or late. So once the time was told, it goes on from there by the monotonic clock, which nobody can
        set. On Windows that one also counts while the computer sleeps."""
        return time.time() if self._offset is None else time.monotonic() + self._offset

    def _cut(self, token: str) -> bool:
        """Whether leaving (the dawqol login ended or changed since the look began) or quitting stops the look."""
        return self._token != token or self._stopping.is_set()

    def _old(self) -> bool:
        """Whether this look's list may not be what dawqol.com wants any more: the sends changed since, or it's been
        minutes (files on their way up). Then the next look, right away, asks again and goes on from there."""
        if self._stale or time.monotonic() - self._asked > 2 * EVERY:
            self._wake.set()
            return True
        return False

    async def _wanted(self, message: dict, token: str) -> bool:
        """Right before a message goes out at once: whether dawqol.com still wants it, just like this. Nothing can be
        taken back after that, and since this look asked, the send may have been paused, changed or deleted, or
        Telegram linked on another computer."""
        if not self._stale and time.monotonic() - self._asked < 5:
            return True
        try:
            work = await self._list(token)
        except (OSError, ValueError) as error:
            log.info("Telegram: dawqol.com didn't answer (%s)", error)
            return False
        return any(each["key"] == message["key"] and each["hash"] == message["hash"] for each in work.get("messages", []))

    def _going(self, token: str) -> None:
        """Cut when the look has to stop (see _cut): before each download and upload, at every upload part, and right
        before a send. So nothing more goes on Telegram that dawqol.com might not hear about, and leave() or the next
        start takes over within moments."""
        if self._cut(token):
            raise Cut()

    async def _drops(self, items: list, token: str) -> Optional[bool]:
        """Takes back what isn't wanted on Telegram's schedule any more, one request for each chat, and tells
        dawqol.com what it took back, also when it has to stop halfway (a wait, Telegram away). Says what _report
        says, True when there was nothing to tell."""
        done = []
        try:
            for peer, group in by_chat(items):
                if self._cut(token):  # leaving or quitting: leave(), or the next look, takes back the rest
                    break
                done += await self._take_back(peer, group, token)
        except Cut:
            pass
        finally:
            heard = await self._report(done, token) if done else True
        return heard

    async def _carry_out(self, message: dict, token: str) -> Optional[dict]:
        """Schedules one message, or sends it when its time has come. None: try again at the next look."""
        from telethon import errors

        result = {"key": message["key"], "peer": message["peer"], "at": message["at"], "hash": message["hash"]}
        if self._late(message):
            return None
        note = ""
        try:
            peer = await self._peer(message["peer"], token)
            tried, ids = await self._put(message, peer, token)
        except (Cut, Late):
            return None  # leaving or quitting, not wanted like this any more, or too close to its time by now: none of it went
        except NoChat:
            note = GONE
        except FileGone:
            note = "A file of this run is gone from dawqol"
        except (errors.ChatWriteForbiddenError, errors.UserIsBlockedError, errors.PeerIdInvalidError, errors.ChannelPrivateError,
                errors.ChatAdminRequiredError, errors.UserBannedInChannelError, errors.InputUserDeactivatedError,
                errors.YouBlockedUserError, errors.ChatRestrictedError, errors.ChatGuestSendForbiddenError) as error:
            log.info("Telegram: a chat refused (%s)", says(error))
            note = GONE
        except errors.ChatSendMediaForbiddenError:
            note = "That group doesn’t let you send files"
        except errors.ChatSendPlainForbiddenError:
            note = "That group doesn’t let you send text"
        except errors.ScheduleTooMuchError:
            note = "That chat has too many scheduled messages (Telegram allows 100)"
        except errors.SlowModeWaitError as error:  # that group's slow mode: this message later, the others now
            log.info("Telegram: a group's slow mode asks to wait %s s", error.seconds)
            return None
        except (errors.FloodError, *ended()):
            raise  # the whole look stops: nothing else would go now either
        except errors.RPCError as error:
            if passing(error):
                return None  # Telegram's own trouble: again at the next look
            log.info("Telegram: refused (%s)", says(error))
            note = f"Telegram turned it down ({says(error)})"
        except ValueError as error:
            if not gave_up(error):
                raise
            return None  # Telegram's own trouble again, the way Telethon says it: the others go now
        if note:
            tried = self._try_of(message["key"])
            words = tried and any("ids" in part for part in tried["parts"])  # they went at once, before the rest failed
            return result | {"state": "failed", "note": note + (" Only the words went out." if words else "")}
        when = tried["when"]
        if message.get("replaces") and when:  # the version before is still there: taken back next (_replaced)
            ids = ids + [number for number in message["replaces"] if number not in ids]
        log.info("Telegram: %s a message with %s files", "scheduled" if when else "sent", len(tried["files"]))
        return result | {"hash": tried["hash"], "state": "scheduled" if when else "sent", "ids": ids,
                         "at": message["at"] if when else int(self._now()), "files": tried["files"]}  # so dawqol.com knows which went

    async def _put(self, message: dict, peer, token: str) -> tuple:
        """The message on Telegram: (what went there, as _tried() notes it; its ids). One whose answer didn't come goes
        again as it was, with the same random ids."""
        before = self._try_of(message["key"])
        for again in (False, True):
            if before and before["hash"] == message["hash"] and not again:
                tried = before
            else:
                tried = attempt(self._account_id, message, [await self._document(file, token) for file in message["files"]], before)
            tried["when"], waited = await self._send_time(message, token), tried.pop("waits", False)
            self._keep_try(message["key"], tried)
            try:  # without an answer, a change has to leave time to take it back, or both versions would go out
                return tried, await self._send(peer, tried, TRY_MARGIN + 20 if message.get("replaces") else SOON, fresh=not before or waited)
            except Exception as error:
                if again or not (file_reference(error) or before and says(error) == "MEDIA_EMPTY"):  # noted long ago: not there any more
                    raise
            for file in message["files"]:  # Telegram wants files named afresh now and then: once more, uploaded again
                self._documents.pop(file["ref"], None)
            before = self._try_of(message["key"])
            if before and before["hash"] != message["hash"]:  # the version before: Telegram doesn't have it, or it would have
                before = None  # named it, whatever its files

    def _late(self, message: dict) -> bool:
        """Whether a message has to wait, or stay as it is. A change this close to its time is left undone: the version
        on the schedule goes out, and dawqol.com stops asking. And one whose answer didn't come (_tried()) may be on
        the schedule: from shortly before its time until it has surely gone out it's left alone, and as long as it may
        be there, another version of it waits (_settle)."""
        wait, tried = message["at"] - self._now(), self._try_of(message["key"])
        if tried and tried["when"] and wait > -OUT_SECONDS:
            return wait <= TRY_MARGIN or tried["hash"] != message["hash"]
        return bool(message.get("replaces")) and wait <= REPLACE_MARGIN

    async def _send_time(self, message: dict, token: str) -> Optional[int]:
        """Right before the send, with the files up: the time to put it on the schedule for, or None to send it now
        (due within seconds, it waits for its time first). Late when the uploads took it too close to its time (_late).
        Cut when leaving or quitting, and when dawqol.com doesn't want it like this any more: the next look goes on
        from there, with the files up."""
        if self._late(message):
            raise Late()
        wait = message["at"] - self._now()
        if 0 < wait <= SOON:
            await asyncio.sleep(wait)
        if (wait > SOON and self._stale) or (wait <= SOON and not await self._wanted(message, token)):
            self._stale = True
            raise Cut()
        self._idle.clear()  # from here until its result is written, stop() waits for it
        self._going(token)
        return message["at"] if wait > SOON else None

    async def _replaced(self, message: dict, token: str) -> None:
        """Takes back the version before of a changed message, once the new one is on the schedule and its result
        written, also when quitting. Until then, and when it can't be done now, the ids before stay with the new one's,
        so the next change or drop takes both back."""
        item = {"key": message["key"], "peer": message["peer"], "ids": message["replaces"]}
        try:
            self._queue(await self._take_back(message["peer"], [item], token))
        except Exception as error:
            log.info("Telegram: the version before stays on the schedule for now (%s)", type(error).__name__)

    async def _peer(self, peer: str, token: str = ""):
        """Telegram wants each chat's own key, which it gives with the chat list: loaded once when it's missing, or
        when Telegram won't say it otherwise (it can refuse a chat it wasn't shown since the start). NoChat when the
        chat isn't there even then. With a look's token, Cut before loading the list when the look has to stop."""
        try:
            return await self._lookup(peer)
        except NoChat:
            if self._dialogs_loaded:
                raise
        if token:
            self._going(token)  # the whole list can take minutes
        await asyncio.wait_for(self._client.get_dialogs(limit=None), ASK_SECONDS * 5)
        self._dialogs_loaded = True  # only once the whole list is in
        return await self._lookup(peer)

    async def _lookup(self, peer: str):
        """One chat's key, from what Telethon knows or from Telegram. NoChat when Telethon doesn't know it and Telegram
        won't say, e.g. CHANNEL_PRIVATE for a group that was left. Telegram's waits, its own trouble and an ended login
        go on up."""
        from telethon import errors

        try:
            return await asyncio.wait_for(self._client.get_input_entity(int(peer)), ASK_SECONDS)
        except ValueError as error:
            if missing(error):
                raise NoChat() from error
            raise
        except errors.RPCError as error:
            if passing(error) or isinstance(error, (errors.FloodError, *ended())):
                raise
            log.info("Telegram: no key for a chat (%s)", says(error))
            raise NoChat() from error

    async def _document(self, file: dict, token: str) -> list:
        """Uploads a file to Telegram once, and names it from then on, for a few hours: [id, access hash, reference]."""
        from telethon import functions, types

        known = self._documents.get(file["ref"])
        if known and time.monotonic() - known[1] < DOCUMENT_HOURS * 3600:
            return known[0]
        self._going(token)
        folder = Path(tempfile.mkdtemp(prefix="dawqol-telegram-"))
        try:
            path = folder / "file"
            await self._loop.run_in_executor(None, self._fetch, file, path)
            got = path.stat().st_size
            if got != file["size"]:  # a download cut short mustn't go out as the whole file
                raise OSError(f"a download stopped at {got} of {file['size']} bytes")
            self._going(token)
            uploaded = await asyncio.wait_for(self._client.upload_file(
                path, file_name=file["name"], part_size_kb=512, progress_callback=lambda sent, size: self._going(token)),
                ASK_SECONDS + file["size"] / SLOWEST)
            media = types.InputMediaUploadedDocument(
                file=uploaded, mime_type=mimetypes.guess_type(file["name"])[0] or "application/octet-stream",
                attributes=[types.DocumentAttributeFilename(file["name"])], force_file=True)
            done = await self._tg(functions.messages.UploadMediaRequest(peer=types.InputPeerSelf(), media=media), ASK_SECONDS * 2)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        document = done.document
        media = [document.id, document.access_hash, b64(document.file_reference)]
        self._documents[file["ref"]] = (media, time.monotonic())
        return media

    async def _send(self, peer, tried: dict, margin: int, fresh: bool = False) -> List[int]:
        """A message's requests to Telegram (_ask_for), in SEND_SECONDS at most. On the schedule they're over margin
        seconds before its time, and with no answer by then the connection goes: Telethon would send the same request
        once more on a new one, and just before its time a message that's there already would go out a second time."""
        when = tried["when"]
        try:
            return await asyncio.wait_for(self._ask_for(peer, tried, fresh),
                                          min(SEND_SECONDS, max(5.0, when - self._now() - margin)) if when else SEND_SECONDS)
        except asyncio.TimeoutError:
            if self._client:
                await quietly(self._client.disconnect())
            raise

    async def _ask_for(self, peer, tried: dict, fresh: bool) -> List[int]:
        """Asks Telegram for a message, as _tried() notes it, for the first time (fresh) or again: its ids. Words that
        went at once before the rest failed aren't repeated."""
        from telethon import errors

        when, ids = tried["when"], []
        try:
            for part in tried["parts"]:
                found = part.get("ids")
                if not found:
                    reply = await self._tg(request_for(peer, part, when), ASK_SECONDS * (2 if len(part["files"]) > 1 else 1))
                    found = message_ids(reply)
                    if not when:
                        part["ids"] = found
                        if "before" in tried and went_by(reply, tried["at"] + OUT_SECONDS / 2):  # the schedule sent that one
                            tried.update(tried.pop("before"))
                ids += found
        except (Exception, asyncio.CancelledError) as error:  # also when its time ran out (_send)
            refused = isinstance(error, errors.RPCError) and not passing(error)
            if when and ids:  # half of it on the schedule: taken back, or it might go out like that
                try:
                    await self._take_back(tried["peer"], [{"key": tried["key"], "peer": tried["peer"], "ids": ids}])
                except Exception as trouble:
                    log.info("Telegram: couldn't take half a message back (%s)", type(trouble).__name__)
                    if refused:
                        raise  # it isn't over then: the next look tries again
            if refused and fresh and (when or not ids):
                # Telegram has none of it. Only after a wait it may: when the connection breaks, Telethon sends a request once
                # more by itself, and then that second one had to wait. So it's asked for again as it was ("waits").
                self._keep_try(tried["key"], tried | {"waits": True} if isinstance(error, errors.FloodError) else None)
            raise
        return ids

    async def _settle(self, wanted: List[dict], token: str = "") -> bool:
        """Takes back the messages whose answer didn't come (_tried()) and that aren't wanted any more, or not like this:
        asked for again, Telegram says which they are. Nothing can be done any more about one shortly before its time,
        or after it: once it has surely gone out, or when leaving (no token), it's forgotten. Whether none is left that
        a later try could still take back. A wait that Telegram asks for, and no answer, go on up."""
        from telethon import errors

        left = False
        for tried in [each for each in self._tried() if each["account"] == self._account_id]:
            if any(message["key"] == tried["key"] and message["hash"] == tried["hash"] for message in wanted):
                continue
            if not self._askable(tried):
                out = not tried["when"] or self._now() > tried["when"] + OUT_SECONDS
                if not token or (out and all(message["key"] != tried["key"] for message in wanted)):  # not another version either
                    log.info("Telegram: a message that isn't wanted any more may have gone out, Telegram never said")
                    self._keep_try(tried["key"], None)
                continue
            if token and self._cut(token):
                return False
            try:
                peer = await self._peer(tried["peer"], token)
                if not self._askable(tried):  # loading the whole chat list can take minutes
                    continue
                ids = await self._send(peer, tried, SOON)
                noted = self._noted().get(str(self._account_id), {}).get(tried["key"], {}).get("ids", [])
                if not set(ids) <= set(noted) and not await self._take_back(
                        tried["peer"], [{"key": tried["key"], "peer": tried["peer"], "ids": ids}], token):
                    left = True  # turned down for now
                    continue
                # With those ids in the ledger its result was written: then only this note of it had stayed (its file was in use)
            except Cut:
                return False
            except NoChat:
                pass  # the chat is gone, and what was scheduled there with it
            except errors.SlowModeWaitError:
                left = True
                continue
            except (errors.FloodError, *ended()):
                raise
            except (errors.RPCError, ValueError) as error:
                if not unreachable(error) and not isinstance(error, errors.RPCError):
                    raise
                if unreachable(error):  # Telegram's own trouble
                    left = True
                    continue
                log.info("Telegram: a message whose answer didn't come isn't there (%s)", says(error))
            self._keep_try(tried["key"], None)
        return not left

    async def _take_back(self, peer: str, items: List[dict], token: str = "") -> List[dict]:
        """Takes one chat's messages ({"key", "peer", "ids"}) off Telegram's schedule, in one request: "gone", with the
        ids, for each once Telegram took them off, or when they can't be on it any more (the chat isn't there even in
        the whole chat list, Telegram doesn't know the ids). Anything else Telegram turns down stays listed, and its
        waits and its own trouble stop the look instead, so nothing still scheduled is called gone."""
        from telethon import errors, functions

        ids = list(dict.fromkeys(number for item in items for number in item["ids"]))
        try:
            if ids:
                chat = await self._peer(peer, token)
                for start in range(0, len(ids), 100):  # a chat holds 100 scheduled messages at most anyway
                    await self._tg(functions.messages.DeleteScheduledMessagesRequest(peer=chat, id=ids[start:start + 100]))
        except NoChat:
            pass  # the chat is gone, and what was scheduled there with it
        except (errors.FloodError, *ended()):
            raise
        except errors.RPCError as error:
            if passing(error):
                raise
            if not unknown(error):
                log.info("Telegram: couldn't take back (%s)", says(error))
                return []
            log.info("Telegram: nothing to take back (%s)", says(error))
        return [{"key": item["key"], "state": "gone", "ids": item["ids"]} for item in items]

    def _downloads(self) -> List[Path]:
        """Folders that a crash left behind."""
        try:
            return [path for path in Path(tempfile.gettempdir()).glob("dawqol-telegram-*") if time.time() - path.stat().st_mtime > 3600]
        except OSError:
            return []

    # dawqol.com

    async def _report(self, results: List[dict], token: str = "", over: bool = False) -> Optional[bool]:
        """Tells dawqol.com what was done on Telegram. Until it has heard, the results wait in a file and go first
        the next time: otherwise it would hand out the same messages again. True when everything got there, None
        when something didn't yet, False when it got there but dawqol.com answered that this computer doesn't hold
        the link of the account it's logged in to (any more): then the look ends, and the next one takes back what
        dawqol.com lists. over: the dawqol login ended, so when dawqol.com doesn't know it any more, that's final."""
        self._tried()  # read before anything leaves the results' file, see there
        if results:
            self._queue(results)
        waiting, linked = self._waiting(), True
        while waiting:
            account = waiting[0]["account"]
            batch = [item for item in waiting if item["account"] == account][:200]
            try:
                reply = await self._ask("POST", "/connect/telegram/done", {"account": account, "results": [item["result"] for item in batch]}, token)
            except urllib.error.HTTPError as error:
                if error.code >= 500 or (error.code in (401, 403) and not over):  # away for now, too full (507), or this login isn't dawqol's
                    log.info("Telegram: dawqol.com didn't hear what was done yet (%s)", error)
                    return None
                log.info("Telegram: dawqol.com turned down what was done (%s)", error)
                reply = None
            except (OSError, ValueError) as error:
                log.info("Telegram: dawqol.com didn't hear what was done yet (%s)", error)
                return None
            for item in batch:
                waiting.remove(item)
            self._keep_waiting()
            if isinstance(reply, dict) and reply.get("holder") is False and account == self._account_id:
                linked = False
        if not linked:
            log.info("Telegram: dawqol.com says Telegram isn't linked here any more")
            self._wake.set()  # the next look takes back what dawqol.com lists, then logs out of Telegram
        return linked

    def _queue(self, results: List[dict], replaced: Optional[List[int]] = None) -> None:
        """Results wait in their file until dawqol.com has heard, and the ledger notes them: both before they're
        posted, so they hold also when dawqol.com doesn't hear, or this process ends right after. replaced: of a
        change, the ids of the version before (see _unheard)."""
        if type(self._account_id) is not int:
            return
        more = {"replaced": list(replaced)} if replaced else {}
        self._waiting().extend({"account": self._account_id, "result": result, **more} for result in results)
        self._keep_waiting()
        self._note(results)
        for result in results:
            if result.get("state") != "gone":  # last, see _tried()
                self._keep_try(result["key"], None)

    def _waiting(self) -> List[dict]:
        if self._unreported is None:
            try:
                found = json.loads((data_dir() / "telegram-results.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                found = []
            self._unreported = [item for item in found if isinstance(item, dict) and type(item.get("account")) is int
                                and isinstance(item.get("result"), dict)] if isinstance(found, list) else []
        return self._unreported

    def _keep_waiting(self) -> None:
        """Uninstalling deletes these two (install.uninstall)."""
        path, temporary = data_dir() / "telegram-results.json", data_dir() / "telegram-results.tmp"
        try:
            if self._unreported:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(self._unreported), encoding="utf-8")
                put_on_disk(temporary)
                temporary.replace(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            log.warning("Telegram: couldn't keep what dawqol.com hasn't heard yet (%s)", error)

    def _forget_unheard(self) -> None:
        """The dawqol login ends: what dawqol.com didn't hear by now it never will, and another login mustn't bring
        it. What of it was on Telegram's schedule was taken back just before."""
        if self._waiting():
            log.info("Telegram: %s results dawqol.com didn't hear go with the login", len(self._unreported))
            self._unreported = []
            self._keep_waiting()

    # Messages on their way

    def _tried(self) -> List[dict]:
        """What went to Telegram without its result written yet, see attempt(). Each is noted in a file before its
        requests go. Mostly that's for a moment. When an answer doesn't come, because the connection broke or this
        process ended, Telegram may have the message or not, and only Telegram knows. It knows each part by its random
        id: asked the same again, it names the message it has, with the same ids, and takes it when it doesn't have it.
        That's how one that's still wanted gets its ids (_put), and how one that isn't any more is taken back (_settle).
        What's on the schedule and what's in the chat don't know of each other, though: sent at once, a message that's
        still on the schedule would go out a second time (_late)."""
        if self._tries is None:
            try:
                found = json.loads((data_dir() / "telegram-tries.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                found = []
            # This process may have ended between writing a result and forgetting this. It goes now, before dawqol.com hears
            # that result: after that, what dawqol.com counts on would be taken back for one that isn't wanted (_settle)
            written = {(item["account"], item["result"].get("key")) for item in self._waiting() if item["result"].get("state") != "gone"}
            self._tries = [tried for tried in found if complete(tried) and (tried["account"], tried["key"]) not in written] \
                if isinstance(found, list) else []
            if self._tries != found:
                self._keep_tries()
        return self._tries

    def _try_of(self, key: str) -> Optional[dict]:
        """What _tried() notes of a message, for the Telegram account it's logged in to."""
        return next((tried for tried in self._tried() if (tried["account"], tried["key"]) == (self._account_id, key)), None)

    def _unsure(self) -> bool:
        """Whether a message may be on the schedule without this computer knowing: then the next look comes sooner, unless
        Telegram asked to wait with it ("waits")."""
        return any(tried["account"] == self._account_id and tried["when"] and not tried.get("waits")
                   and self._now() < tried["when"] + OUT_SECONDS for tried in self._tried())

    def _askable(self, tried: dict) -> bool:
        """Whether a message whose answer didn't come can be asked for on the schedule: not from shortly before its time."""
        return tried["when"] is not None and tried["when"] - self._now() > TRY_MARGIN

    def _keep_try(self, key: str, tried: Optional[dict]) -> None:
        """Notes a message that goes to Telegram now, or forgets it (None): its result is written, or Telegram doesn't
        have it. What's too old for dawqol.com to ask for goes too."""
        before, moment = self._tried(), self._now()
        self._tries = [each for each in before if (each["account"], each["key"]) != (self._account_id, key) and each["at"] > moment - TRY_SECONDS]
        if tried or len(self._tries) < len(before):
            self._tries += [tried] if tried else []
            self._keep_tries()

    def _keep_tries(self) -> None:
        """Uninstalling deletes these two (install.uninstall)."""
        path, temporary = data_dir() / "telegram-tries.json", data_dir() / "telegram-tries.tmp"
        try:
            if self._tries:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(self._tries), encoding="utf-8")
                put_on_disk(temporary)
                temporary.replace(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            log.warning("Telegram: couldn't note what's on its way (%s)", error)

    # The ledger

    def _noted(self) -> Dict[str, Dict[str, dict]]:
        """The ledger: what this computer put on Telegram's schedule and hasn't seen go out or taken back yet,
        {account: {key: {"peer", "ids", "at"}}}. dawqol.com keeps track of it too: this is for when it can't say
        what to take back (see _own()). Read from its file when first needed."""
        if self._ledger is None:
            try:
                found = json.loads((data_dir() / "telegram-ledger.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                found = {}
            self._ledger = {account: {key: entry for key, entry in entries.items() if sound(entry)}
                            for account, entries in found.items() if isinstance(entries, dict)} if isinstance(found, dict) else {}
        return self._ledger

    def _note(self, results: List[dict]) -> None:
        """Keeps the ledger up with what was just done: a message put on the schedule is noted, one that went out
        or was taken back isn't any more. A change Telegram turned down leaves the version before noted: that's
        still on the schedule."""
        noted = self._noted().setdefault(str(self._account_id), {})
        for result in results:
            key, state = result.get("key"), result.get("state")
            if state == "scheduled":
                noted[key] = {"peer": result["peer"], "ids": list(result["ids"]), "at": result["at"]}
            elif state == "sent" or (state == "gone" and not isinstance(result.get("ids"), list)):
                noted.pop(key, None)
            elif state == "gone" and key in noted:
                noted[key]["ids"] = [number for number in noted[key]["ids"] if number not in result["ids"]]
                if not noted[key]["ids"]:
                    del noted[key]
        self._keep_ledger()

    def _keep_ledger(self) -> None:
        """Writes the ledger, without what went out at its time already. Uninstalling deletes these two
        (install.uninstall)."""
        moment = self._now()
        coming = ((account, {key: entry for key, entry in entries.items() if entry["at"] > moment}) for account, entries in self._noted().items())
        self._ledger = {account: entries for account, entries in coming if entries}
        path, temporary = data_dir() / "telegram-ledger.json", data_dir() / "telegram-ledger.tmp"
        try:
            if self._ledger:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(self._ledger), encoding="utf-8")
                put_on_disk(temporary)
                temporary.replace(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            log.warning("Telegram: couldn't note what's on Telegram's schedule (%s)", error)

    def _keep_handed(self, messages: List[dict]) -> None:
        """What another computer put on the schedule is this one's to take back from the moment dawqol.com hands it out to
        replace: that can take minutes (files on their way up), and the dawqol login may end meanwhile (_own)."""
        noted, handed = self._noted().setdefault(str(self._account_id), {}), [message for message in messages if message.get("replaces")]
        for message in handed:
            ids = noted.get(message["key"], {}).get("ids", [])
            noted[message["key"]] = {"peer": message["peer"], "ids": list(dict.fromkeys(ids + message["replaces"])), "at": message["at"]}
        if handed:
            self._keep_ledger()

    def _keep_listed(self, items: List[dict]) -> None:
        """dawqol.com says Telegram isn't linked here any more, and what to take back. The rest of what the ledger noted
        goes out as planned, and the computer with Telegram takes care of it now. So that isn't noted here any more, or
        it would be taken back when the dawqol login ends without a word (_own) before this computer logs out of
        Telegram."""
        listed = {(item["key"], number) for item in items for number in item["ids"]}
        noted = self._noted().get(str(self._account_id), {})
        for key in list(noted):
            noted[key]["ids"] = [number for number in noted[key]["ids"] if (key, number) in listed]
            if not noted[key]["ids"]:
                del noted[key]
        self._keep_ledger()

    def _forget_noted(self) -> None:
        """The Telegram login is gone from here: nothing the ledger noted can be taken back from here any more."""
        self._ledger = {}
        self._keep_ledger()

    def _own(self) -> List[dict]:
        """What this computer put on the schedule of the Telegram account it's logged in to, still to come: what the
        ledger noted, and what waits for dawqol.com to hear (it may have been kept before there was a ledger)."""
        account, moment, found = self._account_id, self._now(), []
        for key, entry in self._noted().get(str(account), {}).items():
            if entry["at"] > moment:
                found.append({"key": key, "peer": entry["peer"], "ids": entry["ids"]})
        return merged(found + self._unheard())

    def _unheard(self, kept: bool = False) -> List[dict]:
        """What this computer put on the schedule of the Telegram account it's logged in to and dawqol.com never heard,
        still to come. kept: dawqol.com still counts on what it heard as on the schedule, so of a change only the
        version before, which it counts on: the new version goes out in its place."""
        account, moment, found = self._account_id, self._now(), []
        for item in self._waiting():
            result = item["result"]
            if item["account"] == account and result.get("state") == "scheduled" and isinstance(result.get("key"), str) \
                    and sound(result) and result["at"] > moment:
                before = item.get("replaced")
                ids = [number for number in before if type(number) is int] if kept and isinstance(before, list) else result["ids"]
                found.append({"key": result["key"], "peer": result["peer"], "ids": ids})
        return [item for item in merged(found) if item["ids"]]

    async def _ask(self, method: str, path: str, body: Optional[dict] = None, token: str = "") -> dict:
        return await self._loop.run_in_executor(None, self._request, method, path, body, token or self._token)

    @staticmethod
    def _http(method: str, path: str, body: Optional[dict], token: str) -> dict:
        from .login import USER_AGENT, tls, whole

        request = urllib.request.Request(
            SITE + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, "Content-Type": "application/json"})
        with whole(), urllib.request.urlopen(request, timeout=30, context=tls()) as reply:
            return json.loads(reply.read(8 * 1024 * 1024))

    def _download(self, file: dict, path: Path) -> None:
        from .login import USER_AGENT, tls, whole

        token = self._token
        request = urllib.request.Request(f"{SITE}/connect/telegram/file/{file['id']}?ref={urllib.parse.quote(file['ref'])}",
                                         headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
        try:
            with whole(), urllib.request.urlopen(request, timeout=60, context=tls()) as reply, open(path, "wb") as out:
                while True:
                    part = reply.read(1024 * 1024)
                    if not part:
                        break
                    out.write(part)
                    if self._token != token or self._stopping.is_set():  # leaving or quitting (see _going)
                        raise Cut()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise FileGone() from error
            if error.code == 409:
                raise Elsewhere() from error
            raise


class FileGone(Exception):
    """dawqol.com no longer has a file that a message would carry."""


class Elsewhere(Exception):
    """dawqol.com hands a file only to the computer with Telegram linked, and that isn't this one any more."""


class NoChat(Exception):
    """A chat that isn't in this Telegram account, even after loading the whole chat list."""


class PasswordLate(Exception):
    """The page didn't send the password's proof in time."""


class Cut(Exception):
    """Leaving (the dawqol login ended or changed) or quitting cut a look short, or the sends changed meanwhile: nothing
    more goes on Telegram."""


class Late(Exception):
    """A message got too close to its time while its files uploaded, see _late(): a change is left undone, and the
    version on the schedule goes out instead."""


def keep_before(token: str) -> None:
    """Keeps the dawqol login that ended, encrypted like the others, until its Telegram login is ended too."""
    try:
        if token:
            save_secret(BEFORE, token.encode())
    except OSError as error:
        log.info("Telegram: couldn't keep the dawqol login that ended (%s)", error)


async def quietly(job, seconds: float = 10) -> None:
    """Waits a little for a goodbye that may not come: a disconnect, a log-out Telegram doesn't answer."""
    try:
        await asyncio.wait_for(job, seconds)
    except Exception as error:
        log.debug("Telegram: %s", type(error).__name__)


def ended() -> tuple:
    """Telegram's answers that mean the login can't be used any more: ended from the phone, the account gone..."""
    from telethon import errors

    return errors.UnauthorizedError, errors.AuthKeyDuplicatedError


def unreachable(error: BaseException) -> bool:
    """Telegram can't be reached just now, or asks to wait: what's left is tried again later."""
    from telethon import errors

    return isinstance(error, (OSError, ConnectionError, asyncio.TimeoutError, errors.FloodError)) \
        or (isinstance(error, errors.RPCError) and passing(error)) or gave_up(error)


def gave_up(error: BaseException) -> bool:
    """Telethon's word for Telegram's own trouble: it asks four times, then raises this instead of the error it got."""
    return isinstance(error, ValueError) and str(error).startswith("Request was unsuccessful")


def passing(error) -> bool:
    """Telegram's own trouble, which passes. Its codes can be negative."""
    from telethon import errors

    return isinstance(error, (errors.ServerError, errors.TimedOutError)) or abs(error.code or 0) >= 500


def unknown(error) -> bool:
    """Telegram's answers to taking back that mean those messages can't be on its schedule: it doesn't know the
    ids, or the chat, or the person is gone from Telegram."""
    return says(error) in ("MESSAGE_ID_INVALID", "MESSAGE_IDS_EMPTY", "PEER_ID_INVALID", "INPUT_USER_DEACTIVATED")


def says(error) -> str:
    """Telegram's own name for an error, such as FILE_REFERENCE_EXPIRED. Telethon keeps it only for errors it has no
    class of its own for; the others are named by their class."""
    from telethon import errors

    if type(error) in (errors.RPCError, errors.InvalidDCError, errors.BadRequestError, errors.UnauthorizedError, errors.ForbiddenError,
                       errors.NotFoundError, errors.AuthKeyError, errors.FloodError, errors.ServerError, errors.TimedOutError):
        return error.message or type(error).__name__
    return re.sub(r"(?<!^)(?=[A-Z])", "_", type(error).__name__.removesuffix("Error")).upper()


def file_reference(error: Exception) -> bool:
    """Telegram wants files named afresh: FILE_REFERENCE_EXPIRED, or FILE_REFERENCE_<n>_EXPIRED for one of an album's."""
    from telethon import errors

    return isinstance(error, errors.RPCError) and says(error).startswith("FILE_REFERENCE_")


def missing(error: ValueError) -> bool:
    """Telethon's way of saying it doesn't know a chat (it says other things with ValueError too)."""
    return str(error).startswith("Could not find the input entity")


def sound(entry: object) -> bool:
    """A message as the ledger notes it, or a result that put one on the schedule: its chat, its ids and its time."""
    return isinstance(entry, dict) and isinstance(entry.get("peer"), str) and type(entry.get("at")) is int \
        and isinstance(entry.get("ids"), list) and all(type(number) is int for number in entry["ids"])


def attempt(account: int, message: dict, media: List[list], before: Optional[dict] = None) -> dict:
    """A message for Telegram as it's noted before it goes (_tried()). "files" are dawqol.com's ids of what it carries.
    Each of "parts" is one request: the words first when they're too long to go under the files, then the files as one
    message. "when" is the time it goes on the schedule for, None when it goes at once, and then a part that went has
    its "ids". before: a try that Telegram may have, of this message, or of the version before a change that came after
    its time. This one gets its random ids, so only one of the two goes out, and notes whose they were ("before"). When
    the two aren't alike enough for that, the version before goes again, unless it only had to wait ("waits", _ask_for):
    then it's most likely not there, and this one goes."""
    parts = [] if media and len(message["text"]) <= CAPTION_LIMIT else [{"text": words, "files": []} for words in pieces(message["text"])]
    if media:
        parts.append({"text": "" if parts else message["text"], "files": media})
    for part in parts:
        part["random"] = [random_id() for _ in part["files"] or [None]]
    tried = {"account": account, "key": message["key"], "peer": message["peer"], "at": message["at"], "hash": message["hash"], "when": None,
             "files": [file["id"] for file in message["files"]], "parts": parts}
    if before:
        if before["hash"] != message["hash"]:
            if len(parts) > 1 or len(before["parts"]) > 1 or len(parts[0]["random"]) > len(before["parts"][0]["random"]):
                return tried if before.get("waits") else before
            tried["before"] = {"hash": before["hash"], "files": before["files"]}
        if "before" in before:
            tried["before"] = before["before"]
        for part, earlier in zip(parts, before["parts"]):
            part["random"] = earlier["random"][:len(part["random"])]
            if "ids" in earlier:
                part["ids"] = earlier["ids"]
    return tried


def complete(tried: object) -> bool:
    """A message as attempt() makes it."""
    return isinstance(tried, dict) and all(type(tried.get(name)) is kind for name, kind in (
        ("account", int), ("key", str), ("peer", str), ("at", int), ("hash", str), ("files", list), ("parts", list))) \
        and (tried.get("when") is None or type(tried["when"]) is int) and tried["parts"] and all(
            isinstance(part, dict) and isinstance(part.get("text"), str) and isinstance(part.get("files"), list)
            and all(isinstance(file, list) and [type(value) for value in file] == [int, int, str] for file in part["files"])
            and isinstance(part.get("random"), list) and [type(value) for value in part["random"]] == [int] * max(1, len(part["files"]))
            and isinstance(part.get("ids", []), list) for part in tried["parts"]) and isinstance(tried.get("before", {}), dict)


def request_for(peer, part: dict, when: Optional[int]):
    """One of a message's parts (attempt()) as a request to Telegram."""
    from telethon import functions, types

    schedule = dt.datetime.fromtimestamp(when, dt.timezone.utc) if when else None
    media = [types.InputMediaDocument(id=types.InputDocument(id=number, access_hash=access, file_reference=base64.b64decode(reference)))
             for number, access, reference in part["files"]]
    if not media:
        return functions.messages.SendMessageRequest(
            peer=peer, message=part["text"], random_id=part["random"][0], no_webpage=True, schedule_date=schedule)
    if len(media) == 1:
        return functions.messages.SendMediaRequest(
            peer=peer, media=media[0], message=part["text"], random_id=part["random"][0], schedule_date=schedule)
    return functions.messages.SendMultiMediaRequest(peer=peer, schedule_date=schedule, multi_media=[
        types.InputSingleMedia(media=item, message=part["text"] if number == len(media) else "", random_id=random)
        for number, (item, random) in enumerate(zip(media, part["random"]), 1)])


def listed(items: object) -> List[dict]:
    """Messages to take back as dawqol.com lists them ({"key", "peer", "ids"}), without anything else."""
    return [{"key": item["key"], "peer": item["peer"], "ids": item["ids"]} for item in items if isinstance(item, dict)
            and isinstance(item.get("key"), str) and isinstance(item.get("peer"), str) and isinstance(item.get("ids"), list)
            and all(type(number) is int for number in item["ids"])] if isinstance(items, list) else []


def merged(items: List[dict]) -> List[dict]:
    """One {"key", "peer", "ids"} for each key, with the ids of all of them."""
    found: Dict[str, dict] = {}
    for item in items:
        known = found.setdefault(item["key"], {"key": item["key"], "peer": item["peer"], "ids": []})
        known["ids"] = known["ids"] + [number for number in item["ids"] if number not in known["ids"]]
    return list(found.values())


def by_chat(items: List[dict]) -> List[tuple]:
    """Messages to take back, by chat, in the order they first come: one request takes back a chat's."""
    chats: Dict[str, List[dict]] = {}
    for item in items:
        chats.setdefault(item["peer"], []).append(item)
    return list(chats.items())


def kept_secret(session: str, keys: Optional[dict]) -> bytes:
    """The Telegram login as it's kept here, with dawqol's app keys to open it with (see _open_kept)."""
    return json.dumps({"session": session, **(keys or {})}).encode()


def kept_login(saved: bytes) -> tuple:
    """(session, app keys or None) from the kept login. Logins kept before 0.9.0 are the session alone."""
    text = saved.decode()
    try:
        found = json.loads(text)
    except ValueError:
        return text, None
    if isinstance(found, dict) and isinstance(found.get("session"), str):
        return found["session"], app_keys(found)
    return text, None


def app_keys(keys: object) -> Optional[dict]:
    if isinstance(keys, dict) and type(keys.get("api_id")) is int and isinstance(keys.get("api_hash"), str):
        return {"api_id": keys["api_id"], "api_hash": keys["api_hash"]}
    return None


def wait_words(seconds: int) -> str:
    """Telegram's waits as people say them: "a minute", "25 minutes", "3 hours"."""
    minutes = max(1, round(seconds / 60))
    if minutes < 90:
        return "a minute" if minutes == 1 else f"{minutes} minutes"
    return f"{round(minutes / 60)} hours"


def answer(step: str, **parts) -> dict:
    return {"type": "telegram", "step": step, **parts}


def display(user) -> str:
    name = " ".join(filter(None, (getattr(user, "first_name", ""), getattr(user, "last_name", "")))).strip()
    return name or (f"@{user.username}" if getattr(user, "username", "") else "Telegram")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def random_id() -> int:
    return secrets.randbits(63)


def pieces(text: str) -> List[str]:
    """Telegram's longest message is 4096 characters: longer words go as several, split between lines."""
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > TEXT_LIMIT:
            parts += [current] if current else []
            parts, current, line = parts + [line[:TEXT_LIMIT]], "", line[TEXT_LIMIT:]
        if len(current) + len(line) > TEXT_LIMIT:
            parts.append(current)
            current = ""
        current += line
    parts += [current] if current.strip() else []
    return [part.strip("\n") for part in parts if part.strip()] or [text[:TEXT_LIMIT] or "…"]


def made_messages(result) -> list:
    """The messages of Telegram's answer to a send: what it made, or what was there already."""
    from telethon import types

    if isinstance(result, types.UpdateShortSentMessage):
        return [result]  # it has the message's id and date itself
    return [update.message for update in getattr(result, "updates", [])
            if isinstance(update, (types.UpdateNewScheduledMessage, types.UpdateNewMessage, types.UpdateNewChannelMessage))]


def message_ids(result) -> List[int]:
    """The ids of what a send made: scheduled messages have their own."""
    return [message.id for message in made_messages(result)]


def went_by(result, moment: float) -> bool:
    """Whether the message that Telegram's answer to a send names was in the chat by then already."""
    return any(message.date.timestamp() <= moment for message in made_messages(result) if getattr(message, "date", None))
