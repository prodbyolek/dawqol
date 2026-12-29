"""The loader's Telegram part (dawqol/telegram.py) against a stand-in for Telegram: it gets Telethon's real requests,
so their names and fields are checked, but nothing leaves this computer."""
import asyncio
import base64
import datetime as dt
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from telethon import errors, functions, types
from telethon.tl.tlobject import TLRequest
from telethon.tl.types import RpcError

from dawqol import telegram as tg

NAMES = {1: "a.wav", 2: "b.mid", 3: "c.wav", 9: "gone.wav"}
SRP_ID = 0x7FFF_FFFF_FFFF_FFF1  # more than JavaScript's numbers hold
DELETE = functions.messages.DeleteScheduledMessagesRequest
SENDS = (functions.messages.SendMessageRequest, functions.messages.SendMediaRequest, functions.messages.SendMultiMediaRequest)


def message(peer="555", at=None, text="Hi Maya!\n• a.wav\n• b.mid", files=(1, 2), **more):
    """One of the messages dawqol.com asks for (telegram_work() in api/sender.py)."""
    at = int(time.time()) + 3600 if at is None else at
    return {"key": f"5:{at}:{peer}", "peer": peer, "at": at, "hash": "a" * 32, "text": text,
            "files": [{"id": number, "ref": f"ref{number}", "name": NAMES[number], "size": 6} for number in files], **more}


def b64(data):
    return base64.b64encode(data).decode()


def wait_for(check):
    end = time.monotonic() + 8
    while not check():
        if time.monotonic() > end:
            raise AssertionError("took too long")
        time.sleep(0.02)


def refused(status):
    return urllib.error.HTTPError("https://dawqol.com/connect/telegram", status, "no", {}, None)


def random_ids(request):
    """The random id of each part of a message."""
    return [item.random_id for item in request.multi_media] if isinstance(request, functions.messages.SendMultiMediaRequest) else [request.random_id]


class FakeTelegram:
    """Telegram as the logged-in client sees it: the chats, what it was asked, and what it should turn down once. It
    knows messages by their random ids the way the real one does (measured on 2026-12-19), see take()."""

    def __init__(self):
        self.calls = []
        self.uploads = []
        self.known = {555: types.InputPeerUser(555, 1)}  # what it finds without the chat list
        self.later = {-1001234: types.InputPeerChannel(1234, 2)}  # what it finds once the chat list is loaded
        self.refuse = {}  # request type -> error
        self.lose = []  # request types whose next answer gets lost: Telegram did what they ask, and the loader doesn't hear
        self.again = {}  # request type -> how it turns down the same request once more, which Telethon sent by itself when the connection broke
        self.planned, self.chat = {}, {}  # random id -> the message's number: on the schedule, and in the chats
        self.times = {}  # a message's number -> the time it's scheduled for, or when it went out
        self.dialogs = []
        self.logged_out = False
        self.log_out_answer = True
        self.disconnects = 0
        self.connected = True
        self.next_id = 100

    async def connect(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def disconnect(self):
        self.disconnects += 1
        self.connected = False

    async def log_out(self):
        self.logged_out = True
        return self.log_out_answer

    async def get_me(self):
        return types.User(id=1, is_self=True, first_name="Olek")

    async def get_input_entity(self, peer):
        if peer in self.known:
            return self.known[peer]
        raise ValueError(f"Could not find the input entity for {peer}")

    async def get_dialogs(self, limit=None):
        self.calls.append(("dialogs", limit))
        error = self.refuse.pop("dialogs", None)
        if error:
            raise error
        if limit is None:
            self.known.update(self.later)
        return self.dialogs

    async def upload_file(self, path, file_name, part_size_kb, progress_callback=None):
        self.uploads.append((file_name, Path(path).read_bytes()))
        if progress_callback:  # after each part, as Telethon does: these files are one part
            progress_callback(6, 6)
        return types.InputFile(id=len(self.uploads), parts=1, name=file_name, md5_checksum="")

    async def __call__(self, request):
        if not isinstance(request, TLRequest):  # Telethon takes only requests: a coroutine passed by mistake fails there too
            raise TypeError(f"not a Telegram request: {type(request).__name__}")
        if not self.connected:
            raise ConnectionError("Cannot send requests while disconnected")
        if isinstance(request, functions.auth.LogOutRequest):
            error = self.refuse.pop(type(request), None)
            if error:
                raise error
            self.logged_out = True
            return types.auth.LoggedOut()
        if isinstance(request, functions.help.GetConfigRequest):  # asked when the login opens, for the time
            error = self.refuse.pop(type(request), None)
            if error:
                raise error
            return SimpleNamespace(date=dt.datetime.fromtimestamp(int(time.time()), dt.timezone.utc))
        self.calls.append(request)
        error = self.refuse.pop(type(request), None)
        if error:
            raise error
        answer = self.answer(request)
        if type(request) in self.lose:
            self.lose.remove(type(request))
            self.connected = False  # Telethon gave up reconnecting
            raise ConnectionError("Connection to Telegram failed 3 time(s)")
        if type(request) in self.again:
            raise self.again.pop(type(request))
        return answer

    def answer(self, request):
        if isinstance(request, functions.messages.UploadMediaRequest):
            number = len(self.uploads)
            return types.MessageMediaDocument(document=types.Document(
                id=number, access_hash=number * 10, file_reference=b"ref", date=None, mime_type="x", size=6, dc_id=2, attributes=[]))
        if isinstance(request, SENDS):
            ids, scheduled = self.take(request)
            dates = [dt.datetime.fromtimestamp(self.times[number], dt.timezone.utc) for number in ids]
            if isinstance(request, functions.messages.SendMessageRequest) and not scheduled:
                return types.UpdateShortSentMessage(id=ids[0], pts=1, pts_count=1, date=dates[0])
            made = [types.UpdateNewScheduledMessage(message=SimpleNamespace(id=number, date=date)) if scheduled
                    else types.UpdateNewMessage(message=SimpleNamespace(id=number, date=date), pts=1, pts_count=1) for number, date in zip(ids, dates)]
            return types.Updates(updates=[types.UpdateMessageID(id=number, random_id=mark) for number, mark in zip(ids, random_ids(request))] + made,
                                 users=[], chats=[], date=None, seq=0)
        if isinstance(request, DELETE):  # the same answer for numbers that aren't there. A random id is free again after it
            self.planned = {mark: number for mark, number in self.planned.items() if number not in request.id}
        return types.Updates(updates=[], users=[], chats=[], date=None, seq=0)

    def take(self, request):
        """(a message's numbers, whether it's on the schedule). Random ids that are on the schedule already name that
        message again, whatever the request says now, and nothing changes there. Those of a message in a chat do the
        same for one that goes at once. The two don't know of each other: what's still on the schedule goes out a
        second time when it's sent at once, and what went out gets on the schedule again."""
        moment, marks = time.time(), random_ids(request)
        for mark, number in list(self.planned.items()):
            if self.times[number] + 11 <= moment:  # it goes out 2 to 11 seconds after its time, with a number of the chat's
                self.chat[mark] = self.planned.pop(mark) + 1000
                self.times[number + 1000] = self.times[number] + 5
        at = request.schedule_date.timestamp() if request.schedule_date else 0
        scheduled = at - moment >= 10  # one that's due sooner goes at once
        known = self.planned if scheduled else self.chat
        if any(mark in known for mark in marks):
            return [known[mark] for mark in marks], scheduled
        ids = list(range(self.next_id, self.next_id + len(marks)))
        self.next_id += len(ids)
        known.update(zip(marks, ids))
        self.times.update(dict.fromkeys(ids, at if scheduled else moment))
        return ids, scheduled

    def sent(self):
        return [call for call in self.calls if isinstance(call, SENDS)]

    def kinds(self):
        return [type(call).__name__ for call in self.calls if not isinstance(call, tuple)]

    def deleted(self):
        """The ids of each take-back request, in order."""
        return [call.id for call in self.calls if isinstance(call, DELETE)]


class FakeLogin:
    """Telegram while linking: a QR code that runs out once, then the account's password, wrong the first time."""

    def __init__(self):
        self.waits = [asyncio.TimeoutError(), errors.SessionPasswordNeededError(None)]  # what each wait for a scan gives
        self.renewals = []  # what Telegram answers when a new code is asked for, a new code when it's empty
        self.checks, self.logged_in, self.timeouts, self.moved = [], None, [], []
        self.session = SimpleNamespace(save=lambda: "saved-session")

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def qr_login(self):
        return FakeCode(self)

    async def _switch_dc(self, number):
        self.moved.append(number)

    async def __call__(self, request):
        if isinstance(request, functions.account.GetPasswordRequest):
            return types.account.Password(
                new_algo=None, new_secure_algo=None, secure_random=b"", has_password=True, hint="the usual", srp_B=b"\x02" * 256, srp_id=SRP_ID,
                current_algo=types.PasswordKdfAlgoSHA256SHA256PBKDF2HMACSHA512iter100000SHA256ModPow(salt1=b"s1", salt2=b"s2", g=3, p=b"\x01" * 256))
        if isinstance(request, functions.auth.CheckPasswordRequest):
            self.checks.append(request.password)
            if len(self.checks) == 1:
                raise errors.PasswordHashInvalidError(None)
            return types.auth.Authorization(user=types.User(id=1, first_name="Olek", username="olek"))
        if isinstance(request, functions.auth.ImportLoginTokenRequest) and self.moved:
            return types.auth.LoginTokenSuccess(authorization=types.auth.Authorization(user=types.User(id=1, first_name="Olek", username="olek")))
        raise AssertionError(f"not while linking: {request}")

    async def _on_login(self, user):
        self.logged_in = user
        return user  # as Telethon's does


class FakeCode:
    def __init__(self, login):
        self.login, self.number = login, 0
        self.expires = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
        self._resp = types.auth.LoginToken(expires=self.expires, token=b"A" * 30)  # where Telethon's QRLogin keeps the answer

    @property
    def url(self):
        return f"tg://login?token={'A' * 40}{self.number}"

    async def wait(self, timeout=None):
        self.login.timeouts.append(timeout)
        if not self.login.waits:
            await asyncio.sleep(3600)  # nobody scans it
        given = self.login.waits.pop(0)
        if isinstance(given, BaseException):
            raise given
        return given  # scanned: the user

    async def recreate(self):
        given = self.login.renewals.pop(0) if self.login.renewals else types.auth.LoginToken(expires=self.expires, token=b"A" * 30)
        if isinstance(given, BaseException):
            raise given
        self.number += 1
        self._resp = given


class Harness(unittest.TestCase):
    """A linked loader with dawqol.com, the files and the kept login all pretend, run in a loop of the test's own."""

    def setUp(self):
        self.client = FakeTelegram()
        self.work = {"linked": True, "messages": [], "drop": []}
        self.posts, self.asked, self.told, self.secrets = [], [], [], {}
        self.down = set()  # paths dawqol.com doesn't answer just now, or "POST /path" for one way only
        self.replies = {}  # path -> what dawqol.com answers a POST there: a reply, an HTTP status it turns it down with, or a function of the body
        self.files = {1: b"RIFF-a", 2: b"MThd-b", 3: b"RIFF-c"}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for name, fake in (("save_secret", lambda name, data: self.secrets.__setitem__(name, data)),
                           ("load_secret", lambda name: self.secrets.get(name)),
                           ("forget_secret", lambda name: self.secrets.pop(name, None)),
                           ("data_dir", lambda: self.home)):
            patcher = patch.object(tg, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(tg.Telegram, "_new_client", side_effect=AssertionError("a test without its own pretend Telegram"))
        patcher.start()  # never the real one, also not by mistake
        self.addCleanup(patcher.stop)
        self.telegram = tg.Telegram(request=self.request, fetch=self.fetch)
        self.telegram.tell = self.told.append
        self.telegram._client, self.telegram._token, self.telegram._account_id = self.client, "token", 1
        self.telegram._keys = {"api_id": 1, "api_hash": "0" * 32}
        self.telegram._checked = time.monotonic()  # Telegram answered just now

    def request(self, method, path, body, token):
        self.assertEqual(token, "token")
        self.asked.append((method, path))
        if path.partition("?")[0] in self.down or f"{method} {path.partition('?')[0]}" in self.down:
            raise OSError("dawqol.com is away")
        if method == "GET":
            return self.work
        reply = self.replies.get(path, {"count": 1})
        reply = reply(body) if callable(reply) else reply
        if isinstance(reply, int):
            raise refused(reply)
        self.posts.append((path, body))
        return reply

    def fetch(self, file, path):
        if file["id"] not in self.files:
            raise tg.FileGone()
        Path(path).write_bytes(self.files[file["id"]])

    def go(self, job):
        async def run():
            self.telegram._loop = asyncio.get_running_loop()
            self.telegram._stop, self.telegram._wake, self.telegram._lock = asyncio.Event(), asyncio.Event(), asyncio.Lock()
            return await job()

        return asyncio.run(run())

    def sync(self):
        """One look at what dawqol.com wants: what it reported back."""
        self.posts.clear()
        self.go(self.telegram._sync)
        return self.reported()

    def reported(self):
        return [result for path, body in self.posts if path == "/connect/telegram/done" for result in body["results"]]

    def kept(self):
        """What waits in its file for dawqol.com to hear."""
        try:
            return json.loads((self.home / "telegram-results.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def noted(self):
        """The ledger's file: what this computer noted it put on Telegram's schedule."""
        path = self.home / "telegram-ledger.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def tried(self):
        """The file with what went to Telegram without its result written yet."""
        path = self.home / "telegram-tries.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def ending(self):
        """The file with what's left of ending a Telegram login."""
        path = self.home / "telegram-ending.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def start_again(self, token="token", opened=True):
        """The loader after a restart: it knows what's in its files. opened: its Telegram login is open already."""
        keys, self.telegram = self.telegram._keys, tg.Telegram(request=self.request, fetch=self.fetch)
        self.telegram.tell, self.telegram._token, self.telegram._keys = self.told.append, token, keys
        self.telegram._checked = time.monotonic()
        if opened:
            self.client.connected = True
            self.telegram._client, self.telegram._account_id = self.client, 1


class SendTest(Harness):
    def test_a_coming_run_goes_on_telegrams_schedule_and_each_file_uploads_once(self):
        first = message()
        self.work["messages"] = [first, message(peer="-1001234", at=first["at"])]
        results = self.sync()
        self.assertEqual(self.asked[0], ("GET", "/connect/telegram?account=1"))  # it says which account it's logged in to
        self.assertEqual(self.client.uploads, [("a.wav", b"RIFF-a"), ("b.mid", b"MThd-b")])  # once, for both chats
        uploads = [call for call in self.client.calls if isinstance(call, functions.messages.UploadMediaRequest)]
        self.assertTrue(all(isinstance(call.peer, types.InputPeerSelf) and call.media.force_file for call in uploads))
        self.assertEqual([call.media.attributes[0].file_name for call in uploads], ["a.wav", "b.mid"])
        album, other = self.client.sent()
        self.assertIsInstance(album, functions.messages.SendMultiMediaRequest)
        self.assertEqual(album.schedule_date, dt.datetime.fromtimestamp(first["at"], dt.timezone.utc))
        self.assertEqual([item.message for item in album.multi_media], ["", first["text"]])  # the words under the last file
        self.assertEqual([item.media.id.id for item in album.multi_media], [1, 2])
        self.assertEqual(album.peer.user_id, 555)
        self.assertEqual(other.peer.channel_id, 1234)  # found once the chat list was loaded
        # The files it carried go with it, so dawqol.com's history knows which went where
        self.assertEqual(results[0], {"key": first["key"], "peer": "555", "at": first["at"], "hash": "a" * 32, "state": "scheduled",
                                      "ids": [100, 101], "files": [1, 2]})
        self.assertEqual((results[1]["state"], results[1]["ids"], results[1]["files"]), ("scheduled", [102, 103], [1, 2]))
        self.assertTrue(all(body["account"] == 1 for path, body in self.posts))
        self.assertEqual((self.telegram.report["busy"], self.telegram.report["problem"]), (False, ""))

    def test_long_words_go_first_and_a_message_whose_time_has_come_goes_now(self):
        text = "Hi!\n" + ("x" * 100 + "\n") * 50
        self.work["messages"] = [message(at=int(time.time()) - 60, text=text, files=(3,))]
        result, = self.sync()
        sent = self.client.sent()
        self.assertEqual([type(call).__name__ for call in sent], ["SendMessageRequest", "SendMessageRequest", "SendMediaRequest"])
        self.assertTrue(all(call.schedule_date is None for call in sent))
        self.assertTrue(all(call.no_webpage for call in sent[:2]))
        self.assertTrue(all(len(call.message) <= tg.TEXT_LIMIT for call in sent[:2]))
        self.assertEqual("\n".join(call.message for call in sent[:2]), text.rstrip("\n"))
        self.assertEqual(sent[2].message, "")
        self.assertEqual((result["state"], result["ids"], result["files"]), ("sent", [100, 101, 102], [3]))
        self.assertAlmostEqual(result["at"], time.time(), delta=5)

    def test_words_that_went_out_now_arent_repeated_when_the_files_have_to_wait(self):
        text = "Hi!\n" + ("x" * 100 + "\n") * 15
        self.work["messages"] = [message(at=int(time.time()) - 60, text=text, files=(3,))]
        self.client.refuse[functions.messages.SendMediaRequest] = errors.ServerError(None, "INTERNAL", 500)
        self.assertEqual(self.sync(), [])
        result, = self.sync()  # again: only the file
        self.assertEqual([type(call).__name__ for call in self.client.sent()], ["SendMessageRequest", "SendMediaRequest", "SendMediaRequest"])
        self.assertEqual((result["state"], result["ids"]), ("sent", [100, 101]))
        self.assertEqual(self.tried(), [])

        self.client.refuse[functions.messages.SendMediaRequest] = errors.ChatSendMediaForbiddenError(None)
        self.work["messages"] = [message(at=int(time.time()) - 60, text=text + "more", files=(3,))]
        result, = self.sync()  # a group that takes words but no files: said so
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["note"], "That group doesn’t let you send files Only the words went out.")

    def test_a_message_due_within_seconds_waits_and_goes_at_its_time(self):
        at = int(time.time()) + 2
        self.work["messages"] = [message(at=at, files=())]
        result, = self.sync()
        call, = self.client.sent()
        self.assertIsNone(call.schedule_date)
        self.assertGreaterEqual(time.time(), at)
        self.assertEqual((result["state"], result["ids"]), ("sent", [100]))

    def test_dawqols_clock_counts_when_this_computers_is_wrong(self):
        for off in (7200, -7200, 45, -45):  # two hours: what another system on the same computer can leave behind
            self.client.calls.clear()
            at = int(time.time()) + (60 if abs(off) < 60 else 1800)
            soon, late = message(at=at, files=()), message("-1001234", int(time.time()) - 60, files=())
            self.work = {"linked": True, "messages": [soon, late], "drop": [], "now": int(time.time())}
            with self.subTest(off=off), patch.object(tg, "time", SimpleNamespace(time=lambda: time.time() + off, monotonic=time.monotonic)):
                first, second = self.sync()
                self.assertEqual((first["state"], first["at"], second["state"]), ("scheduled", at, "sent"))
                self.assertLess(abs(second["at"] - time.time()), 5)
                self.assertEqual([call.schedule_date and int(call.schedule_date.timestamp()) for call in self.client.sent()], [at, None])
                self.assertIn(soon["key"], [each["key"] for each in self.telegram._own()])  # still to come, so it can be taken back
                self.assertLess(abs(self.telegram._now() - time.time()), 3)

    def test_a_clock_set_right_during_an_upload_makes_nothing_go_out_early(self):
        """Windows does that soon after a start, when the first look may have files to upload."""
        upload = self.client.upload_file
        for off in (7200, -7200):
            clock, at = [off], int(time.time()) + 1800

            async def set_right(*given, **named):
                clock[0] = 0
                return await upload(*given, **named)

            self.client.calls.clear()
            self.telegram._documents.clear()
            self.work = {"linked": True, "messages": [message(at=at)], "drop": [], "now": int(time.time())}
            with self.subTest(off=off), patch.object(self.client, "upload_file", set_right), \
                    patch.object(tg, "time", SimpleNamespace(time=lambda: time.time() + clock[0], monotonic=time.monotonic)):
                self.assertEqual([(each["state"], each["at"]) for each in self.sync()], [("scheduled", at)])
                self.assertEqual((clock[0], [int(call.schedule_date.timestamp()) for call in self.client.sent()]), (0, [at]))

    def test_a_clock_that_may_be_right_is_left_alone(self):
        for said in (int(time.time()), "soon", None):  # the last two are nothing dawqol.com says
            self.work["now"] = said
            self.sync()
            self.assertLess(abs(self.telegram._now() - time.time()), 0.1)

    def test_a_changed_message_takes_the_one_before_off_the_schedule_once_its_there(self):
        self.work["messages"] = [message(files=(), replaces=[41, 42])]
        result, gone = self.sync()
        self.assertEqual(self.client.kinds(), ["SendMessageRequest", "DeleteScheduledMessagesRequest"])
        self.assertEqual(self.client.calls[-1].id, [41, 42])
        # Its result is written before the take-back, with the ids before, so quitting in between loses nothing
        self.assertEqual((result["state"], result["ids"][1:]), ("scheduled", [41, 42]))
        self.assertEqual(gone, {"key": result["key"], "state": "gone", "ids": [41, 42]})
        self.assertEqual(self.noted()["1"][result["key"]]["ids"], result["ids"][:1])

    def test_quitting_right_after_a_change_went_on_the_schedule_still_takes_back_the_version_before(self):
        self.work["messages"] = [message(files=(), replaces=[41, 42])]
        real = self.telegram._queue

        def queue(results, replaced=None):
            real(results, replaced)
            self.telegram._stopping.set()  # Quit, just as the new version's result is written

        with patch.object(self.telegram, "_queue", queue):
            result, gone = self.sync()
        # stop() waits for that too: nothing may change again, and then both versions would go out
        self.assertEqual(self.client.kinds(), ["SendMessageRequest", "DeleteScheduledMessagesRequest"])
        self.assertEqual(self.client.deleted(), [[41, 42]])
        self.assertEqual((result["ids"][1:], gone), ([41, 42], {"key": result["key"], "state": "gone", "ids": [41, 42]}))

    def test_leaving_while_dawqol_is_away_leaves_a_change_it_didnt_hear_in_place_of_the_version_it_counts_on(self):
        self.down.add("/connect/telegram/done")  # dawqol.com doesn't hear the change: it counts on the version before
        self.work["messages"] = [message(files=(), replaces=[41, 42])]
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.client.deleted(), [[41, 42]])  # taken back once the new one was on the schedule
        self.secrets["telegram"] = b"kept"
        self.down.add("/connect/telegram/leave")  # and it's away while logging out of dawqol
        self.go(lambda: self.telegram._leave("token", time.monotonic() + 30))
        # The version before, once more in case it's still there, but not the new one: that goes out in its place
        self.assertEqual(self.client.deleted(), [[41, 42], [41, 42]])
        self.assertTrue(self.client.logged_out)
        # dawqol.com hears all of that once it can be reached, with the dawqol login that ended
        self.assertEqual((self.secrets, self.noted()), ({"telegram-before": b"token"}, {}))
        self.down.clear()
        self.go(self.telegram._end_later)
        self.assertEqual([result["state"] for result in self.reported()], ["scheduled", "gone", "gone"])
        self.assertEqual((self.secrets, self.kept(), self.ending()), ({}, [], None))

    def test_a_version_before_that_cant_be_taken_back_yet_stays_with_the_new_one(self):
        for error in (errors.ServerError(None, "INTERNAL", 500), errors.ChatAdminRequiredError(None)):  # trouble, or turned down
            self.client.refuse[DELETE] = error
            self.work["messages"] = [message(files=(), replaces=[41, 42])]
            result, = self.sync()
            self.assertEqual((result["state"], result["ids"][1:]), ("scheduled", [41, 42]))  # the next change takes all back

    def test_a_change_just_before_its_time_is_left_undone(self):
        self.work["messages"] = [message(files=(), replaces=[41], at=int(time.time()) + tg.REPLACE_MARGIN - 5)]
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.client.calls, [])  # the version on the schedule goes out: both would otherwise

    def test_what_isnt_wanted_is_taken_back_and_an_unlink_logs_out_after(self):
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}]
        self.assertEqual(self.sync(), [{"key": "5:9:555", "state": "gone", "ids": [7]}])  # with what it took back
        self.assertEqual(self.client.calls[-1].id, [7])
        self.assertTrue(self.telegram.report["linked"])
        self.secrets["telegram"] = b"session"
        self.work.update(linked=False, drop=[{"key": "5:9:-1001234", "peer": "-1001234", "ids": [8]}])
        self.assertEqual(self.sync(), [{"key": "5:9:-1001234", "state": "gone", "ids": [8]}])
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.telegram.report["linked"], self.secrets), (False, {}))

    def test_a_chats_messages_are_taken_back_in_one_request(self):
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7, 8]}, {"key": "5:9:-1001234", "peer": "-1001234", "ids": [3]},
                             {"key": "6:9:555", "peer": "555", "ids": [9]}]
        self.assertEqual([result["key"] for result in self.sync()], ["5:9:555", "6:9:555", "5:9:-1001234"])
        self.assertEqual(self.client.deleted(), [[7, 8, 9], [3]])

    def test_a_take_back_that_has_to_wait_is_not_reported_as_done(self):
        self.client.refuse[DELETE] = errors.FloodWaitError(None, capture=120)
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}]
        self.assertEqual(self.sync(), [])
        self.assertIn("wait 2 minutes", self.telegram.report["problem"])
        self.assertEqual(self.sync(), [{"key": "5:9:555", "state": "gone", "ids": [7]}])

    def test_take_backs_done_before_a_stop_are_still_reported_and_trouble_isnt_called_gone(self):
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}, {"key": "6:9:555", "peer": "555", "ids": [8]}]
        self.client.refuse[DELETE] = errors.MessageIdInvalidError(None)
        self.assertEqual(self.sync(), [{"key": "5:9:555", "state": "gone", "ids": [7]}, {"key": "6:9:555", "state": "gone", "ids": [8]}])  # not there: gone

        calls = []

        async def second_fails(client, request):
            calls.append(request)
            if len(calls) == 2:
                raise errors.ServerError(None, "INTERNAL", 500)
            return types.Updates(updates=[], users=[], chats=[], date=None, seq=0)

        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}, {"key": "5:9:-1001234", "peer": "-1001234", "ids": [8]}]
        with patch.object(FakeTelegram, "__call__", second_fails):
            self.assertEqual(self.sync(), [{"key": "5:9:555", "state": "gone", "ids": [7]}])  # the first chat, not the one Telegram had trouble with

    def test_a_take_back_telegram_turns_down_stays_listed(self):
        self.client.refuse[DELETE] = errors.ChatAdminRequiredError(None)
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}, {"key": "5:9:-1001234", "peer": "-1001234", "ids": [8]}]
        self.assertEqual(self.sync(), [{"key": "5:9:-1001234", "state": "gone", "ids": [8]}])  # the other chat still goes
        self.assertEqual(self.telegram.report["problem"], "")

    def test_refusals_become_notes_and_telegrams_own_trouble_is_tried_again(self):
        for error, note in ((errors.ChatWriteForbiddenError(None), tg.GONE),
                            (errors.ChatSendMediaForbiddenError(None), "doesn’t let you send files"),
                            (errors.ScheduleTooMuchError(None), "too many scheduled messages"),
                            (errors.MediaEmptyError(None), "(MEDIA_EMPTY)"),  # Telegram's own name, not "BAD_REQUEST"
                            (errors.RPCError(None, "SOMETHING_ODD", 400), "(SOMETHING_ODD)")):
            self.client.refuse[functions.messages.SendMultiMediaRequest] = error
            self.work["messages"] = [message()]
            result, = self.sync()
            self.assertEqual(result["state"], "failed")
            self.assertIn(note, result["note"])
            self.assertNotIn("files", result)
        first, other, text = message(), message(peer="-1001234", files=()), functions.messages.SendMessageRequest
        for number, error in enumerate((errors.ServerError(None, "INTERNAL", 500), errors.RPCError(None, "Timeout", -503),  # its codes can be negative
                                        ValueError("Request was unsuccessful 4 time(s)"))):  # Telethon's word for it, once it asked four times
            self.client.refuse[functions.messages.SendMultiMediaRequest] = error
            self.work["messages"] = [first, dict(other, key=f"{number}:9:-1001234")]
            self.assertEqual([result["key"] for result in self.sync()], [f"{number}:9:-1001234"])  # the others go meanwhile
            self.assertIsInstance(self.client.sent()[-1], text)
        self.work["messages"] = [message(peer="777"), message(files=(9,), hash="b" * 32)]  # a chat that isn't there, a file dawqol lost
        self.assertEqual([result["note"] for result in self.sync()], [tg.GONE, "A file of this run is gone from dawqol"])
        self.assertEqual(self.client.calls.count(("dialogs", None)), 1)  # the chat list is loaded once

    def test_the_chat_list_counts_only_once_its_all_in(self):
        self.client.refuse["dialogs"] = errors.FloodWaitError(None, capture=300)
        self.work["messages"] = [message(peer="-1001234")]
        self.assertEqual(self.sync(), [])  # not "that chat isn't there": it wasn't looked for
        self.assertIn("wait 5 minutes", self.telegram.report["problem"])
        self.assertEqual(self.sync()[0]["state"], "scheduled")  # loaded at the next look
        self.telegram._dialogs_loaded = False
        self.client.known.pop(-1001234)
        self.go(self.telegram._chats)  # the picker's 400 chats aren't all of them
        self.assertFalse(self.telegram._dialogs_loaded)

        async def stuck(peer):
            raise ValueError("Request was unsuccessful 3 time(s)")  # Telethon's word for Telegram's own trouble

        with patch.object(self.client, "get_input_entity", stuck):
            self.work["messages"], self.work["drop"] = [message(peer="-1001234")], [{"key": "5:9:-1001234", "peer": "-1001234", "ids": [3]}]
            self.assertEqual(self.sync(), [])  # neither a missing chat nor taken back

    def test_telegrams_waits_stop_the_look_and_say_so_but_one_groups_slow_mode_doesnt(self):
        self.work["messages"] = [message(), message(peer="-1001234")]
        self.client.refuse[functions.messages.SendMultiMediaRequest] = errors.FloodWaitError(None, capture=300)
        self.assertEqual(self.sync(), [])
        self.assertIn("wait 5 minutes", self.telegram.report["problem"])
        self.assertEqual(len(self.client.sent()), 1)  # it didn't go on to the next one
        self.client.refuse[functions.messages.SendMultiMediaRequest] = errors.SlowModeWaitError(None, capture=30)
        results = self.sync()  # that group later, the other chat now
        self.assertEqual([(result["peer"], result["state"]) for result in results], [("-1001234", "scheduled")])
        self.assertEqual(self.telegram.report["problem"], "")
        self.assertEqual([result["state"] for result in self.sync()], ["scheduled", "scheduled"])

    def test_half_a_message_on_the_schedule_is_taken_back_when_the_rest_fails(self):
        self.client.refuse[functions.messages.SendMediaRequest] = errors.ServerError(None, "INTERNAL", 500)
        self.work["messages"] = [message(text="x" * 2000, files=(1,))]
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.client.kinds()[-3:], ["SendMessageRequest", "SendMediaRequest", "DeleteScheduledMessagesRequest"])
        self.assertEqual(self.client.calls[-1].id, [100])

    def test_files_named_too_long_ago_are_uploaded_again(self):
        self.client.refuse[functions.messages.SendMediaRequest] = errors.FileReferenceExpiredError(None)
        self.work["messages"] = [message(files=(1,))]
        result, = self.sync()
        self.assertEqual(result["state"], "scheduled")
        self.assertEqual(len(self.client.uploads), 2)
        # In an album Telegram says which one, in words Telethon has no class for
        self.client.refuse[functions.messages.SendMultiMediaRequest] = errors.rpc_message_to_error(RpcError(400, "FILE_REFERENCE_1_EXPIRED"), None)
        self.work["messages"] = [message(peer="-1001234")]
        result, = self.sync()
        self.assertEqual(result["state"], "scheduled")
        self.assertEqual([name for name, _ in self.client.uploads], ["a.wav", "a.wav", "b.mid", "a.wav", "b.mid"])

    def test_files_are_known_by_their_ref_and_named_again_only_for_a_while(self):
        self.work["messages"] = [message(files=(1,))]
        self.sync()
        self.files[1] = b"RIFF-x"  # dawqol.com handed the number to a new file: its ref is new
        self.work["messages"] = [dict(message(files=(1,), peer="-1001234"), files=[{"id": 1, "ref": "new", "name": "x.wav", "size": 6}])]
        self.sync()
        self.assertEqual(self.client.uploads, [("a.wav", b"RIFF-a"), ("x.wav", b"RIFF-x")])
        self.telegram._documents = {ref: (media, made - tg.DOCUMENT_HOURS * 3600) for ref, (media, made) in self.telegram._documents.items()}
        self.work["messages"] = [message(files=(1,), at=int(time.time()) + 7200)]
        self.sync()
        self.assertEqual(len(self.client.uploads), 3)  # uploaded afresh after a few hours

    def test_a_download_cut_short_doesnt_go_out(self):
        self.files[1] = b"RIF"  # 3 of the 6 bytes
        self.work["messages"] = [message(files=(1,))]
        self.assertEqual(self.sync(), [])
        self.assertEqual((self.client.uploads, self.client.sent()), ([], []))

    def test_an_ended_login_is_forgotten_and_dawqol_told_until_it_heard(self):
        self.secrets["telegram"] = b"session"
        self.client.refuse[functions.messages.SendMultiMediaRequest] = errors.AuthKeyUnregisteredError(None)
        self.work["messages"] = [message()]
        self.down.add("POST /connect/telegram")
        self.assertEqual(self.sync(), [])
        self.assertEqual((self.telegram.report["linked"], self.secrets), (False, {}))
        self.assertTrue(self.telegram._lost_unsaid)
        self.down.clear()
        self.go(self.telegram._look)  # the next look tells it
        self.assertIn(("/connect/telegram", {"lost": True}), self.posts)
        self.assertFalse(self.telegram._lost_unsaid)

    def test_what_dawqol_left_on_the_schedule_for_the_computer_with_telegram_isnt_taken_back_later(self):
        first = int(time.time()) + 3600
        ours, left = f"5:{first}:555", f"6:{first}:555"
        (self.home / "telegram-ledger.json").write_text(json.dumps({"1": {
            ours: {"peer": "555", "ids": [7, 8], "at": first}, left: {"peer": "555", "ids": [3], "at": first}}}), encoding="utf-8")
        # Telegram is linked on another computer now. This one takes back what's listed, and the rest goes out as planned
        self.work.update(linked=False, drop=[{"key": ours, "peer": "555", "ids": [7]}])
        self.client.refuse[DELETE] = errors.FloodWaitError(None, capture=300)  # it has to stop right after it heard that
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.noted(), {"1": {ours: {"peer": "555", "ids": [7], "at": first}}})
        self.secrets["telegram"] = b"kept"
        self.telegram._token = ""  # removed on the dashboard before its next look: what it noted goes
        self.go(self.telegram._logged_out)
        self.assertEqual(self.client.deleted(), [[7], [7]])
        self.assertTrue(self.client.logged_out)

    def test_what_dawqol_didnt_hear_goes_first_and_nothing_goes_twice(self):
        self.work["messages"] = [message(files=())]
        self.down.add("/connect/telegram/done")
        self.assertEqual(self.sync(), [])
        self.assertEqual([(item["account"], item["result"]["state"]) for item in self.kept()], [(1, "scheduled")])
        self.asked.clear()
        self.assertEqual(self.sync(), [])  # still away: no new work either, or it would go out again
        self.assertEqual(self.asked, [("POST", "/connect/telegram/done")])
        self.down.clear()
        self.work["messages"] = []  # dawqol.com, once it has heard, doesn't hand it out again
        again = tg.Telegram(request=self.request, fetch=self.fetch)  # the loader started again meanwhile
        again._client, again._token, again._account_id, again._keys = self.client, "token", 1, self.telegram._keys
        self.telegram = again
        self.assertEqual([result["state"] for result in self.sync()], ["scheduled"])  # the kept one
        self.assertEqual(len(self.client.sent()), 1)
        self.assertFalse((self.home / "telegram-results.json").exists())


class Clock(Harness):
    """With a clock of its own."""

    def setUp(self):
        super().setUp()
        self.now = time.time()
        patcher = patch.object(tg.time, "time", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)


class LostAnswerTest(Clock):
    """A message goes to Telegram and no answer comes back: the connection broke, or this process ended. Telegram may
    have it or not. Asked the same again, with the same random ids, it says so (see _tried)."""

    TEXT, FILE, ALBUM = SENDS

    def lose(self, wanted, kind):
        """A look whose message gets to Telegram, and then the connection breaks before the answer is here."""
        self.work["messages"] = [wanted]
        self.client.lose = [kind]
        self.assertEqual(self.sync(), [])
        self.client.connected = True  # the next look opens the login again

    def test_one_that_is_still_wanted_is_asked_for_again_and_isnt_there_twice(self):
        wanted = message()
        self.lose(wanted, self.ALBUM)
        tried, = self.tried()  # written before it went
        self.assertEqual((tried["account"], tried["key"], tried["hash"], tried["when"]), (1, wanted["key"], wanted["hash"], wanted["at"]))
        self.assertEqual((self.kept(), self.noted()), ([], {}))
        result, = self.sync()
        self.assertEqual((result["state"], result["ids"], result["files"]), ("scheduled", [100, 101], [1, 2]))
        first, again = self.client.sent()
        self.assertEqual((random_ids(first), first.schedule_date), (random_ids(again), again.schedule_date))
        self.assertEqual(sorted(self.client.planned.values()), [100, 101])
        self.assertEqual((len(self.client.uploads), self.tried()), (2, []))

    def test_also_after_a_restart_and_when_telegram_never_got_it(self):
        self.lose(message(files=()), self.TEXT)
        self.start_again()
        self.assertEqual([result["ids"] for result in self.sync()], [[100]])
        self.assertEqual(list(self.client.planned.values()), [100])
        self.client.refuse[self.TEXT] = ConnectionError("Connection to Telegram failed 3 time(s)")  # this one didn't get there
        self.work["messages"] = [message(peer="-1001234", files=())]
        self.assertEqual(self.sync(), [])
        self.start_again()
        self.assertEqual([result["ids"] for result in self.sync()], [[101]])
        self.assertEqual((list(self.client.planned.values()), self.tried()), ([100, 101], []))

    def test_one_that_changed_since_is_taken_back_before_the_new_version_goes_there(self):
        wanted = message(files=())
        self.lose(wanted, self.TEXT)
        self.work["messages"] = [dict(wanted, text="Hello!", hash="b" * 32)]
        result, = self.sync()
        self.assertEqual(self.client.kinds(), ["SendMessageRequest", "SendMessageRequest", "DeleteScheduledMessagesRequest", "SendMessageRequest"])
        self.assertEqual((result["hash"], result["ids"], self.client.deleted()), ("b" * 32, [101], [[100]]))
        self.assertEqual((list(self.client.planned.values()), self.tried()), ([101], []))

    def test_one_that_isnt_wanted_any_more_is_taken_back(self):
        for gone in (lambda: self.sync(),  # paused, or its send deleted
                     lambda: self.work.update(linked=False) or self.sync(),  # unlinked on the page
                     lambda: self.go(lambda: self.telegram._leave("token", time.monotonic() + 30)),  # Log out in the tray
                     lambda: self.go(self.telegram._logged_out)):  # the computer removed on the dashboard
            self.client = FakeTelegram()
            self.start_again()
            self.work = {"linked": True, "messages": [], "drop": []}
            self.secrets["telegram"] = b"kept"
            self.lose(message(), self.ALBUM)
            self.work["messages"] = []
            self.posts.clear()
            gone()
            self.assertEqual((self.client.planned, self.client.deleted()), ({}, [[100, 101]]))
            self.assertEqual((self.reported(), self.tried()), ([], []))  # dawqol.com never heard of it
        self.assertTrue(self.client.logged_out)

    def test_a_dawqol_login_that_ended_waits_with_logging_out_until_telegram_answers_again(self):
        self.secrets["telegram"] = kept = tg.kept_secret("kept", self.telegram._keys)
        self.lose(message(files=()), self.TEXT)
        self.client.lose = [self.TEXT]  # and again
        self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})  # what use("") does first
        self.go(self.telegram._logged_out)
        self.assertEqual((self.client.logged_out, len(self.client.planned), self.secrets), (False, 1, {"telegram": kept}))
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(self.telegram._end_later)
        self.assertEqual((self.client.logged_out, self.client.planned, self.secrets), (True, {}, {}))

    def test_around_its_time_its_left_alone_and_later_it_goes_at_once_or_telegram_names_the_one_in_the_chat(self):
        for got_there, ids in ((True, [1100]), (False, [100])):
            self.client = FakeTelegram()
            self.start_again()
            wanted = message(at=int(self.now) + 100, files=())
            if got_there:
                self.lose(wanted, self.TEXT)
            else:
                self.client.refuse[self.TEXT] = ConnectionError("Connection to Telegram failed 3 time(s)")
                self.work["messages"] = [wanted]
                self.assertEqual(self.sync(), [])
            for after in (-tg.TRY_MARGIN, -5, 3, 100):  # sent at once now, one on the schedule would go out a second time
                self.now = wanted["at"] + after
                self.assertEqual(self.sync(), [])
            self.assertEqual(len(self.client.sent()), 1)
            self.now = wanted["at"] + tg.OUT_SECONDS + 1
            result, = self.sync()
            self.assertEqual((result["state"], result["ids"]), ("sent", ids))
            self.assertEqual((list(self.client.chat.values()), self.client.planned, self.tried()), (ids, {}, []))

    def test_the_looks_come_sooner_while_one_may_be_on_the_schedule_unknown(self):
        self.assertFalse(self.telegram._unsure())
        wanted = message(files=())
        self.lose(wanted, self.TEXT)
        self.assertTrue(self.telegram._unsure())
        self.now = wanted["at"] + tg.OUT_SECONDS + 1
        self.assertFalse(self.telegram._unsure())

    def test_one_that_changed_since_doesnt_go_out_in_both_versions_and_dawqol_hears_which_did(self):
        for files, kind in (((), self.TEXT), ((1, 2), self.ALBUM)):
            for got_there in (True, False):
                self.client = FakeTelegram()
                self.start_again()
                before = message(at=int(self.now) + 100, files=files)
                changed = dict(before, text="Hello!", files=before["files"][:1], hash="b" * 32)
                if got_there:
                    self.lose(before, kind)
                else:
                    self.client.refuse[kind] = ConnectionError("Connection to Telegram failed 3 time(s)")
                    self.work["messages"] = [before]
                    self.assertEqual(self.sync(), [])
                self.work["messages"] = [changed]  # changed while this computer was off
                self.now = before["at"] + 5
                self.assertEqual(self.sync(), [])
                self.now = before["at"] + tg.OUT_SECONDS + 1
                result, = self.sync()
                went = before if got_there else changed
                self.assertEqual((result["state"], result["hash"], result["files"]), ("sent", went["hash"], [file["id"] for file in went["files"]]))
                self.assertEqual((len(self.client.chat), self.client.planned, self.tried()), (max(1, len(went["files"])), {}, []))

    def test_versions_too_unlike_to_tell_apart_go_as_the_one_before(self):
        wanted = message(at=int(self.now) + 100, text="x" * 2000, files=(1,))  # its words, then its file
        self.lose(wanted, self.FILE)
        self.assertEqual(len(self.client.planned), 2)
        self.work["messages"] = [dict(wanted, text="Hello!", hash="b" * 32)]
        self.now = wanted["at"] + tg.OUT_SECONDS + 1
        result, = self.sync()
        self.assertEqual((result["hash"], result["state"], result["ids"], result["files"]), (wanted["hash"], "sent", [1100, 1101], [1]))
        self.assertEqual(len(self.client.chat), 2)

    def test_a_change_whose_answer_got_lost_still_takes_back_the_version_before_close_to_its_time(self):
        wanted = message(at=int(self.now) + 130, files=(), replaces=[41])
        self.lose(wanted, self.TEXT)
        self.now = wanted["at"] - tg.REPLACE_MARGIN + 15  # too late to begin a change, not to finish one
        result, gone = self.sync()
        self.assertEqual((result["state"], result["ids"], gone["ids"]), ("scheduled", [100, 41], [41]))
        self.assertEqual(self.client.deleted(), [[41]])

    def test_a_change_waits_while_the_version_before_may_be_there(self):
        wanted, other = message(files=()), message(peer="-1001234", files=())
        self.lose(wanted, self.TEXT)
        self.client.refuse[self.TEXT] = errors.ServerError(None, "INTERNAL", 500)  # when asked again
        self.work["messages"] = [dict(wanted, text="Hello!", hash="b" * 32), other]
        self.assertEqual([result["key"] for result in self.sync()], [other["key"]])
        self.assertEqual([result["hash"] for result in self.sync() if result["key"] == wanted["key"]], ["b" * 32])
        self.assertEqual(self.client.deleted(), [[100]])

    def test_one_that_telegram_turned_down_isnt_noted_so_the_next_try_is_right_at_its_time(self):
        self.client.refuse[self.TEXT] = errors.ChatWriteForbiddenError(None)
        self.work["messages"] = [message(files=())]
        self.assertEqual([result["state"] for result in self.sync()], ["failed"])
        self.assertEqual(self.tried(), [])

    def test_one_that_had_to_wait_is_asked_for_again_as_it_was_because_telegram_may_have_it(self):
        """The connection broke, Telethon sent the request once more by itself, and that one had to wait."""
        for error in (errors.FloodWaitError(None, capture=300), errors.SlowModeWaitError(None, capture=30)):
            for wait in (3600, -60):  # on the schedule, and at once
                for there in (True, False):  # Telegram has the first one, or it never got there
                    with self.subTest(error=type(error).__name__, wait=wait, there=there):
                        self.client = FakeTelegram()
                        self.start_again()
                        (self.client.again if there else self.client.refuse)[self.TEXT] = error
                        self.work["messages"] = [message(at=int(self.now) + wait, files=())]
                        self.assertEqual(self.sync(), [])
                        self.assertTrue(self.tried()[0]["waits"])
                        self.assertFalse(self.telegram._unsure())  # asking sooner helps nobody
                        self.start_again()
                        result, = self.sync()
                        self.assertEqual((result["ids"], len(self.client.planned) + len(self.client.chat), self.tried()), ([100], 1, []))

    def test_one_that_had_to_wait_and_is_turned_down_then_is_forgotten_and_a_newer_version_goes_instead(self):
        for wanted, kind in ((message(files=()), self.TEXT), (message(at=int(self.now) + 100, text="x" * 2000, files=(1,)), self.TEXT)):
            self.client = FakeTelegram()
            self.start_again()
            self.client.refuse[kind] = errors.FloodWaitError(None, capture=300)
            self.work["messages"] = [wanted]
            self.assertEqual(self.sync(), [])
            if not wanted["files"]:
                self.client.refuse[kind] = errors.ChatWriteForbiddenError(None)
                self.assertEqual([result["state"] for result in self.sync()], ["failed"])
            else:  # too unlike the new one to tell them apart: the old one is most likely not there, so the new one goes
                self.work["messages"] = [dict(wanted, text="Hello!", hash="b" * 32)]
                self.now = wanted["at"] + tg.OUT_SECONDS + 1
                self.assertEqual([(result["state"], result["hash"]) for result in self.sync()], [("sent", "b" * 32)])
            self.assertEqual(self.tried(), [])

    def test_a_result_written_just_before_this_process_ended_counts(self):
        for noted in (True, False):  # it ended right before forgetting it, or before writing the ledger too
            self.client = FakeTelegram()
            self.start_again()
            self.down.add("/connect/telegram/done")
            self.work["messages"] = [message(files=())]
            keep = self.telegram._keep_try
            with patch.object(self.telegram, "_keep_try", lambda key, tried: keep(key, tried) if tried else None):
                self.assertEqual(self.sync(), [])
            self.assertEqual((len(self.kept()), len(self.tried())), (1, 1))
            if not noted:
                (self.home / "telegram-ledger.json").unlink()
            self.down.clear()
            self.work["messages"] = []
            for states in (["scheduled"], []):  # two starts later, only the file with what's on its way could still have it
                self.start_again()
                self.assertEqual([result["state"] for result in self.sync()], states)
            self.assertEqual((self.client.deleted(), list(self.client.planned.values()), self.tried()), ([], [100], []))

    def test_a_note_that_couldnt_be_deleted_doesnt_take_its_message_back(self):
        self.work["messages"] = [message(files=())]
        keep = self.telegram._keep_tries
        with patch.object(self.telegram, "_keep_tries", lambda: keep() if self.telegram._tries else None):  # the file was in use just then
            self.assertEqual([result["state"] for result in self.sync()], ["scheduled"])
        self.assertEqual((self.kept(), len(self.tried())), ([], 1))
        self.work["messages"] = []  # dawqol.com heard that it's on the schedule, and counts on it
        self.start_again()
        self.assertEqual(self.sync(), [])
        self.assertEqual((self.client.deleted(), list(self.client.planned.values()), self.tried()), ([], [100], []))

    def test_without_an_answer_in_time_the_connection_goes(self):
        real, limits, wait_for, self.now = FakeTelegram.__call__, [], asyncio.wait_for, int(self.now)

        async def silent(client, request):
            if isinstance(request, SENDS):
                await asyncio.sleep(3600)
            return await real(client, request)

        async def waits(job, seconds):
            limits.append(round(seconds))
            return await wait_for(job, 0.05 if seconds in (tg.SEND_SECONDS, tg.ASK_SECONDS) else seconds)

        for ahead, change, limit in ((3600, {}, tg.SEND_SECONDS),
                                     (45, {}, 45 - tg.SOON),  # over in time: just before its time, asking again would send it
                                     (100, {"replaces": [41]}, 80 - tg.TRY_MARGIN)):  # with time left to ask again, or both versions go out
            self.client = FakeTelegram()
            (self.home / "telegram-tries.json").unlink(missing_ok=True)
            self.start_again()
            self.work["messages"] = [message(at=self.now + ahead, files=(), **change)]
            with patch.object(FakeTelegram, "__call__", silent), patch.object(asyncio, "wait_for", waits):
                self.assertEqual(self.sync(), [])
            self.assertIn(limit, limits)
            # Telethon would send it again on its next connection, whenever that is
            self.assertEqual((self.client.connected, self.client.disconnects, len(self.tried())), (False, 1, 1))

    def test_a_login_ended_from_the_phone_meanwhile_and_linked_again_still_finds_it(self):
        self.lose(message(files=()), self.TEXT)
        self.client.refuse[self.TEXT] = errors.AuthKeyUnregisteredError(None)
        self.assertEqual(self.sync(), [])
        self.assertFalse(self.telegram.report["linked"])
        self.telegram._client, self.telegram._account_id, self.client.connected = self.client, 1, True
        self.assertEqual([result["ids"] for result in self.sync()], [[100]])
        self.assertEqual(len(self.client.planned), 1)

    def test_another_accounts_and_a_damaged_file_are_left_alone(self):
        self.lose(message(files=()), self.TEXT)
        found = self.tried()
        self.work["messages"] = []
        (self.home / "telegram-tries.json").write_text(json.dumps([dict(found[0], account=2)]), encoding="utf-8")
        self.start_again()
        self.assertEqual(self.sync(), [])
        self.assertEqual((len(self.client.sent()), len(self.tried())), (1, 1))
        part = found[0]["parts"][0]
        for damaged in ("", "{}", "[1]", json.dumps([dict(found[0], when="soon")]), json.dumps([dict(found[0], parts=[dict(part, random=[])])]),
                        json.dumps([dict(found[0], parts=[dict(part, files=[[1, 2]])])])):
            (self.home / "telegram-tries.json").write_text(damaged, encoding="utf-8")
            self.start_again()
            self.assertEqual(self.sync(), [])
        self.assertEqual(len(self.client.sent()), 1)

    def test_one_that_isnt_wanted_any_more_once_its_time_came_is_forgotten_and_the_log_says_what_may_have_happened(self):
        wanted = message(at=int(self.now) + 100, files=())
        self.lose(wanted, self.TEXT)
        self.work["messages"] = []  # paused
        self.now = wanted["at"] - 20  # too close to its time to ask for it
        self.assertEqual((self.sync(), len(self.client.sent()), len(self.tried())), ([], 1, 1))
        self.work["messages"] = [wanted]  # resumed in time: still one message
        self.assertEqual((self.sync(), len(self.client.sent()), len(self.tried())), ([], 1, 1))
        self.work["messages"] = []
        self.now = wanted["at"] + tg.OUT_SECONDS + 1
        with self.assertLogs(tg.log, "INFO") as said:
            self.assertEqual((self.sync(), len(self.client.sent()), self.tried()), ([], 1, []))
        self.assertIn("may have gone out", " ".join(said.output))

    def test_leaving_just_before_its_time_says_so_too(self):
        wanted = message(at=int(self.now) + 100, files=())
        self.lose(wanted, self.TEXT)
        self.now = wanted["at"] - 20
        with self.assertLogs(tg.log, "INFO") as said:
            self.go(self.telegram._logged_out)
        self.assertIn("may have gone out", " ".join(said.output))
        self.assertEqual((self.client.logged_out, len(self.client.sent()), self.tried()), (True, 1, []))

    def test_another_accounts_is_forgotten_after_a_few_days(self):
        wanted = message(at=int(self.now) + 100, files=())
        self.lose(wanted, self.TEXT)
        self.telegram._account_id, self.work["messages"] = 2, []
        self.now = wanted["at"] + 3600
        self.assertEqual((self.sync(), len(self.tried())), ([], 1))
        self.now = wanted["at"] + tg.TRY_SECONDS + 60
        self.work["messages"] = [message(peer="-1001234", files=())]
        self.sync()
        self.assertEqual(self.tried(), [])


class WantedTest(Harness):
    """A send that changes on the page while this computer still uploads for it."""

    def during_the_upload(self, then):
        real = self.client.upload_file

        async def upload(path, file_name, part_size_kb, progress_callback=None):
            self.client.upload_file = real
            then()
            return await real(path, file_name, part_size_kb, progress_callback)

        self.client.upload_file = upload

    def test_a_send_paused_or_changed_meanwhile_doesnt_go_on_the_schedule_as_it_was(self):
        first = message()
        for now in ([], [dict(first, text="Hello!", hash="b" * 32)]):
            self.client.calls.clear()
            self.telegram._documents.clear()
            self.work["messages"] = [first]

            def then(now=now):
                self.work["messages"] = now
                self.telegram._obey({"do": "sync"})  # dawqol.com says the sends changed

            self.during_the_upload(then)
            self.assertEqual(self.sync(), [])
            self.assertEqual((self.client.sent(), self.telegram._wake.is_set()), ([], True))  # the next look comes at once
            uploads = len(self.client.uploads)
            self.assertEqual([result["hash"] for result in self.sync()], [wanted["hash"] for wanted in now])
            self.assertEqual(len(self.client.uploads), uploads)  # with the files up already

    def test_right_before_one_goes_out_now_dawqol_is_asked_whether_its_still_wanted(self):
        def paused():
            self.work["messages"] = []
            self.telegram._asked -= 10  # the upload took a while, and the live connection was down

        def away():
            self.down.add("/connect/telegram")
            self.telegram._asked -= 10

        for then, again in ((paused, 0), (away, 1)):
            self.work["messages"] = [message(at=int(time.time()) - 60)]
            self.during_the_upload(then)
            self.telegram._documents.clear()
            self.assertEqual((self.sync(), self.client.sent()), ([], []))
            self.down.clear()
            self.assertEqual(len(self.sync()), again)

    def test_a_list_that_is_minutes_old_is_asked_for_again(self):
        first = message()
        self.work["messages"] = [first, message(peer="-1001234", at=first["at"])]
        self.during_the_upload(lambda: setattr(self.telegram, "_asked", self.telegram._asked - 2 * tg.EVERY - 1))
        self.assertEqual([result["peer"] for result in self.sync()], ["555"])
        self.assertTrue(self.telegram._wake.is_set())


class LookupTest(Harness):
    """Chats Telegram won't name, and requests it never answers."""

    def test_a_chat_telegram_wont_look_up_fails_on_its_own_and_the_rest_goes(self):
        real = self.client.get_input_entity

        async def lookup(peer):
            if peer == -1009999:  # a private group that was left: Telegram won't say its key
                raise errors.ChannelPrivateError(None)
            return await real(peer)

        self.client.get_input_entity = lookup
        first = message(peer="-1009999")
        self.work["messages"] = [first, message(peer="555", at=first["at"]), message(peer="-1001234", at=first["at"])]
        results = self.sync()
        self.assertEqual([(result["peer"], result["state"]) for result in results],
                         [("-1009999", "failed"), ("555", "scheduled"), ("-1001234", "scheduled")])
        self.assertEqual(results[0]["note"], tg.GONE)
        self.assertEqual(self.client.calls.count(("dialogs", None)), 1)  # looked for in the whole chat list first, once

    def test_a_lookup_telegram_refuses_loads_the_chat_list_and_takes_back_with_its_key(self):
        real = self.client.get_input_entity
        self.client.later = {-1009999: types.InputPeerChannel(9999, 77)}  # a group it's still in: the chat list has its key

        async def lookup(peer):
            if peer == -1009999 and peer not in self.client.known:
                raise errors.ChannelPrivateError(None)  # Telegram turned down asking without the key
            return await real(peer)

        self.client.get_input_entity = lookup
        self.work["drop"] = [{"key": "3:9:-1009999", "peer": "-1009999", "ids": [7, 8]}]
        self.assertEqual(self.sync(), [{"key": "3:9:-1009999", "state": "gone", "ids": [7, 8]}])
        self.assertEqual(self.client.kinds(), ["DeleteScheduledMessagesRequest"])  # gone because it was taken back
        self.assertEqual(self.client.calls[-1].peer.channel_id, 9999)

    def test_telegrams_wait_while_looking_up_a_chat_stops_the_look(self):
        async def flooded(peer):
            raise errors.FloodWaitError(None, capture=120)

        with patch.object(self.client, "get_input_entity", flooded):
            self.work["messages"], self.work["drop"] = [message()], [{"key": "5:9:555", "peer": "555", "ids": [3]}]
            self.assertEqual(self.sync(), [])
        self.assertIn("wait 2 minutes", self.telegram.report["problem"])
        self.assertEqual(self.client.calls, [])

    def test_a_chat_lookup_telegram_never_answers_doesnt_hold_up_every_look(self):
        async def lost(peer):
            await asyncio.sleep(3600)  # asked while Telethon reconnected, then the reconnect failed: never answered

        self.work["messages"] = [message(peer="-1001234")]
        with patch.object(tg, "ASK_SECONDS", 0.1), patch.object(self.client, "get_input_entity", lost):
            self.assertEqual(self.sync(), [])
        self.assertEqual(self.sync()[0]["state"], "scheduled")  # the next look isn't held up


class ContractTest(Harness):
    """What dawqol.com answers the loader's reports, and what the loader does then (api/send_routes.py)."""

    def test_a_report_dawqol_answers_not_the_holder_ends_the_look_and_the_next_takes_back(self):
        first = message(files=())
        self.work["messages"] = [first, message(peer="-1001234", files=(), at=first["at"])]
        self.replies["/connect/telegram/done"] = {"result": "saved", "count": 1, "holder": False}  # unlinked on the page meanwhile
        self.assertEqual([result["key"] for result in self.sync()], [first["key"]])  # taken in, and nothing more went
        self.assertEqual(len(self.client.sent()), 1)
        self.assertEqual(self.kept(), [])
        self.assertTrue(self.telegram._wake.is_set())  # the next look comes at once
        self.replies.clear()
        self.secrets["telegram"] = b"kept"
        self.work = {"linked": False, "messages": [], "drop": [{"key": first["key"], "peer": "555", "ids": [100]}]}
        self.assertEqual(self.sync(), [{"key": first["key"], "state": "gone", "ids": [100]}])
        self.assertEqual(self.client.deleted(), [[100]])
        self.assertTrue(self.client.logged_out)

    def test_a_take_back_dawqol_answers_not_the_holder_also_ends_the_look(self):
        self.work["drop"], self.work["messages"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}], [message(files=())]
        self.replies["/connect/telegram/done"] = {"result": "saved", "count": 1, "holder": False}
        self.assertEqual([result["state"] for result in self.sync()], ["gone"])
        self.assertEqual(self.client.sent(), [])

    def test_an_answer_for_another_account_doesnt_end_the_look(self):
        kept = [{"account": 2, "result": {"key": "4:9:555", "state": "gone", "ids": [3]}}]  # from a login before this one
        (self.home / "telegram-results.json").write_text(json.dumps(kept), encoding="utf-8")
        self.replies["/connect/telegram/done"] = lambda body: {"result": "saved", "count": 1, "holder": body["account"] == 1}
        self.work["messages"] = [message(files=())]
        self.assertEqual([result["state"] for result in self.sync()], ["gone", "scheduled"])
        self.replies["/connect/telegram/done"] = {"result": "saved", "count": 1}  # a dawqol.com from before it said
        self.work["messages"] = [message(files=(), peer="-1001234"), message(files=(), peer="-1001234", at=int(time.time()) + 7200)]
        self.assertEqual(len(self.sync()), 2)

    def test_a_report_dawqol_doesnt_hear_ends_the_look_and_waits_in_its_file(self):
        for status in (401, 502, 507):  # this login isn't dawqol's any more, dawqol.com away, dawqol.com too full
            (self.home / "telegram-results.json").unlink(missing_ok=True)
            self.telegram._unreported = None
            self.client.calls.clear()
            first = message(files=(), at=int(time.time()) + 3600 + status)
            self.work["messages"] = [first, message(peer="-1001234", files=(), at=first["at"])]
            self.replies["/connect/telegram/done"] = status
            self.assertEqual(self.sync(), [])
            self.assertEqual(len(self.client.sent()), 1)  # it stopped after the one dawqol.com didn't hear
            self.assertEqual([item["result"]["key"] for item in self.kept()], [first["key"]])
        self.replies.clear()
        self.work["messages"] = []
        self.assertEqual([result["key"] for result in self.sync()], [first["key"]])  # it goes first the next time

    def test_a_look_ends_when_the_dawqol_login_changes_or_the_loader_quits(self):
        real = FakeTelegram.__call__
        for leave in (lambda: setattr(self.telegram, "_token", "another"), self.telegram._stopping.set):
            self.client.calls.clear()
            first = message(files=(), at=int(time.time()) + 3600 + len(self.posts))
            self.work["messages"] = [first, message(peer="-1001234", files=(), at=first["at"])]

            async def then(client, request, leave=leave):
                answer = await real(client, request)
                if isinstance(request, functions.messages.SendMessageRequest):
                    leave()  # logging out of dawqol, or quitting, while the first message goes
                return answer

            with patch.object(FakeTelegram, "__call__", then):
                self.assertEqual([result["key"] for result in self.sync()], [first["key"]])  # still told, with the login it had
            self.assertEqual(len(self.client.sent()), 1)
            self.telegram._token = "token"
            self.telegram._stopping.clear()


class CutTest(Harness):
    """Leaving and quitting cut a look short, before anything more goes on Telegram."""

    def test_leaving_stops_a_look_between_the_chats_it_takes_back(self):
        self.work["linked"] = False  # unlinked on the page: what's listed goes, then the login
        self.work["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7]}, {"key": "6:9:556", "peer": "556", "ids": [8]}]
        self.client.known[556] = types.InputPeerUser(556, 1)
        real = type(self.client).__call__

        async def call(client, request):
            self.telegram._token = ""  # Log out of this computer: leave() begins during the first chat's
            return await real(client, request)

        with patch.object(type(self.client), "__call__", call):
            self.assertEqual(self.sync(), [{"key": "5:9:555", "state": "gone", "ids": [7]}])
        self.assertEqual(self.client.deleted(), [[7]])  # leave() takes back the rest
        self.assertFalse(self.client.logged_out)  # and logs out itself, after that

    def test_leaving_stops_a_look_before_it_loads_the_whole_chat_list(self):
        self.client.known = {}  # a fresh login knows no chats
        self.telegram._token = ""  # leave() began
        self.assertIsNone(self.go(lambda: self.telegram._carry_out(message(files=()), "token")))
        self.assertEqual(self.client.calls, [])  # the chat list can take minutes

    def test_leaving_cuts_an_upload_short_and_nothing_goes_out(self):
        self.work["messages"] = [message(files=(1, 2))]

        async def upload(path, file_name, part_size_kb, progress_callback=None):
            self.telegram._token = ""  # Log out of this computer: leave() begins
            progress_callback(512 * 1024, 300 * 1024 * 1024)  # Telethon calls it after each part
            raise AssertionError("the upload went on")

        self.client.upload_file = upload
        self.assertEqual(self.sync(), [])
        self.assertEqual((self.client.calls, self.kept()), ([], []))
        self.assertTrue(self.telegram._idle.is_set())

    def test_a_download_stops_when_leaving_begins(self):
        test = self

        class Reply:
            parts = [b"RIFF" * 4, b"data" * 4]

            def read(self, size):
                test.telegram._token = ""  # leaving begins while the file comes down
                return self.parts.pop(0) if self.parts else b""

            def __enter__(self):
                return self

            def __exit__(self, *problem):
                return False

        with patch.object(urllib.request, "urlopen", lambda request, timeout, context: Reply()), self.assertRaises(tg.Cut):
            self.telegram._download({"id": 1, "ref": "ref1"}, self.home / "file")
        self.assertEqual(len(Reply.parts), 1)  # it didn't read on

    def test_an_answer_that_makes_no_sense_is_like_no_internet(self):
        with patch.object(urllib.request, "urlopen", side_effect=http.client.BadStatusLine("hello")):
            for ask in (lambda: self.telegram._http("GET", "/connect/telegram", None, "token"), lambda: self.telegram._download({"id": 1, "ref": "ref1"}, self.home / "file")):
                with self.assertRaises(OSError):  # so it's asked again
                    ask()

    def test_quitting_stops_the_look_right_before_a_send(self):
        self.work["messages"] = [message(at=int(time.time()) + 2, files=())]  # due within seconds: it waits for its time

        async def both():
            look = asyncio.ensure_future(self.telegram._sync())
            await asyncio.sleep(0.2)
            self.telegram._stopping.set()  # Quit, meanwhile
            await look

        self.go(both)
        self.assertEqual((self.client.sent(), self.reported()), ([], []))
        self.assertTrue(self.telegram._idle.is_set())

    def test_quitting_waits_for_a_message_on_its_way_then_sends_nothing_more(self):
        first = message(files=())
        self.work["messages"] = [first, message(peer="-1001234", files=(), at=first["at"])]
        sending, real = threading.Event(), FakeTelegram.__call__

        async def slow(client, request):
            if isinstance(request, functions.messages.SendMessageRequest):
                sending.set()
                await asyncio.sleep(0.5)  # Telegram took it, its answer is on the way
            return await real(client, request)

        with patch.object(FakeTelegram, "__call__", slow):
            self.telegram.start()
            self.addCleanup(self.telegram.stop)
            self.assertTrue(sending.wait(8))
            started = time.monotonic()
            self.telegram.stop()  # Quit
            self.assertGreater(time.monotonic() - started, 0.3)  # it waited for the answer
            written = [item["result"]["key"] for item in self.kept()] + [result["key"] for result in self.reported()]
            self.assertEqual(set(written), {first["key"]})  # in its file or told by then: the next start won't send it again
        self.assertEqual(len(self.client.sent()), 1)

    def test_quitting_waits_as_long_as_a_message_on_its_way_may_take(self):
        waits = []
        self.telegram._idle = SimpleNamespace(wait=waits.append)  # stop() returns at once, noting how long it would wait
        self.telegram.stop()
        self.assertGreaterEqual(waits[0], 2 * tg.ASK_SECONDS)  # an album's request alone may take that long
        # Then taking back its version before, or the parts that went when it took too long
        self.assertGreaterEqual(waits[0], tg.SEND_SECONDS + tg.ASK_SECONDS)
        self.assertGreaterEqual(tg.STOP_SECONDS, waits[0] + tg.END_SECONDS + 8)

    def test_a_message_that_takes_longer_than_quitting_waits_stops_and_its_first_part_is_taken_back(self):
        real = FakeTelegram.__call__

        async def slow(client, request):
            if isinstance(request, functions.messages.SendMessageRequest) and client.sent():
                await asyncio.sleep(60)  # the second of its three parts of words
            return await real(client, request)

        self.work["messages"] = [message(files=(), text=("x" * 4000 + "\n") * 3)]
        with patch.object(FakeTelegram, "__call__", slow), patch.object(tg, "SEND_SECONDS", 0.5, create=True):
            self.assertEqual(self.sync(), [])  # again at the next look
        self.assertEqual((len(self.client.sent()), self.client.deleted()), (1, [[100]]))

    def test_a_dawqol_login_that_ends_cuts_the_look_short_then_takes_back_what_it_noted(self):
        first = message()
        self.work["messages"] = [first, message(peer="-1001234", at=first["at"])]
        self.secrets["telegram"] = b"kept"
        real = FakeTelegram.__call__

        async def then(client, request):
            answer = await real(client, request)
            if isinstance(request, functions.messages.SendMultiMediaRequest):
                self.telegram.use("")  # removed on the dashboard while the first message goes
            return answer

        async def look():
            await self.telegram._sync()
            await asyncio.gather(*(task for task in asyncio.all_tasks() if task is not asyncio.current_task()))  # what use("") started

        with patch.object(FakeTelegram, "__call__", then):
            self.go(look)
        self.assertEqual(len(self.client.sent()), 1)  # the second didn't go
        self.assertEqual(self.client.deleted(), [[100, 101]])  # the first, taken back from what it noted
        # dawqol.com hears that too, with the dawqol login that ended, or its history would say it went out
        self.assertEqual([result["state"] for result in self.reported()], ["scheduled", "gone"])
        self.assertEqual((self.telegram.report["linked"], self.secrets, self.noted(), self.kept()), (False, {}, {}, []))


class LedgerTest(Harness):
    """What this computer notes it put on Telegram's schedule, for when dawqol.com can't say what to take back."""

    def test_the_ledger_follows_what_is_on_the_schedule_also_when_dawqol_doesnt_hear(self):
        first = message(files=())
        later = message(peer="-1001234", files=(), at=first["at"])
        self.work["messages"] = [first, later, message(peer="555", at=int(time.time()) - 60, files=())]  # the last goes now
        self.sync()
        self.assertEqual(self.noted(), {"1": {first["key"]: {"peer": "555", "ids": [100], "at": first["at"]},
                                              later["key"]: {"peer": "-1001234", "ids": [101], "at": first["at"]}}})

        self.client.refuse[functions.messages.SendMessageRequest] = errors.ChatWriteForbiddenError(None)
        self.work["messages"] = [dict(first, hash="b" * 32, replaces=[100])]
        self.assertEqual(self.sync()[0]["state"], "failed")
        self.assertEqual(self.noted()["1"][first["key"]]["ids"], [100])  # a change turned down: the version before is still there

        self.work["messages"], self.work["drop"] = [], [{"key": later["key"], "peer": "-1001234", "ids": [101]}]
        self.sync()
        self.assertEqual(list(self.noted()["1"]), [first["key"]])  # taken back: not noted any more

        self.down.add("/connect/telegram/done")
        third = message(peer="-1001234", files=(), at=first["at"] + 60)
        self.work["messages"], self.work["drop"] = [third], []
        self.assertEqual(self.sync(), [])
        kept, = self.kept()
        self.assertEqual(self.noted()["1"][third["key"]], {"peer": "-1001234", "ids": kept["result"]["ids"], "at": third["at"]})

        self.down.clear()
        self.telegram._ledger = None
        noted = self.noted()
        noted["1"]["5:9:555"] = {"peer": "555", "ids": [1], "at": 9}  # went out at its time long ago
        (self.home / "telegram-ledger.json").write_text(json.dumps(noted), encoding="utf-8")
        self.work["messages"] = [message(peer="555", files=(), at=first["at"] + 120)]
        self.sync()
        self.assertNotIn("5:9:555", self.noted()["1"])
        self.assertEqual(len(self.noted()["1"]), 3)

    def test_a_copy_another_computer_put_there_is_this_ones_to_take_back_once_its_handed_out(self):
        """Replacing it can take minutes, and the dawqol login may end meanwhile: nobody else would take it back then."""
        self.work["messages"] = [message(replaces=[41]), message(peer="-1001234")]
        self.client.refuse[functions.messages.UploadMediaRequest] = errors.ServerError(None, "INTERNAL", 500)  # the files aren't up yet
        self.down.add("/connect/telegram/done")
        self.go(self.telegram._sync)
        self.assertEqual(self.noted()["1"][self.work["messages"][0]["key"]]["ids"][0], 41)
        self.secrets["telegram"] = b"kept"
        self.telegram._token = ""  # removed on the dashboard
        self.go(self.telegram._logged_out)
        self.assertIn(41, [number for ids in self.client.deleted() for number in ids])
        self.assertEqual((self.client.planned, self.client.logged_out, self.noted()), ({}, True, {}))

    def write_ledger(self, coming):
        """What an earlier look noted: two messages in one chat and one in another, one that went out long ago, and one
        on another account's schedule. Plus a result dawqol.com didn't hear, kept by a loader before the ledger."""
        ledger = {"1": {f"5:{coming}:555": {"peer": "555", "ids": [7, 8], "at": coming},
                        f"5:{coming}:-1001234": {"peer": "-1001234", "ids": [3], "at": coming},
                        "5:9:555": {"peer": "555", "ids": [1], "at": 9}},
                  "2": {f"5:{coming}:777": {"peer": "777", "ids": [4], "at": coming}}}
        (self.home / "telegram-ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
        kept = [{"account": 1, "result": {"key": f"6:{coming}:555", "peer": "555", "at": coming, "hash": "a" * 32, "state": "scheduled", "ids": [11]}},
                {"account": 2, "result": {"key": f"6:{coming}:777", "peer": "777", "at": coming, "hash": "a" * 32, "state": "scheduled", "ids": [5]}}]
        (self.home / "telegram-results.json").write_text(json.dumps(kept), encoding="utf-8")
        self.telegram._ledger = self.telegram._unreported = None

    def test_a_dawqol_login_ended_elsewhere_takes_back_what_was_noted_then_logs_out(self):
        self.write_ledger(int(time.time()) + 3600)
        self.secrets["telegram"] = b"kept"
        self.telegram._token = ""  # use("") does this first
        self.go(self.telegram._logged_out)
        self.assertEqual(self.client.deleted(), [[7, 8, 11], [3]])  # one request for each chat, nothing of another account's
        self.assertEqual(self.asked, [])  # that dawqol login is gone: nothing to ask
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.secrets, self.kept(), self.noted()), ({}, [], {}))  # another login mustn't bring the results

    def test_a_dawqol_login_ended_while_telegram_wasnt_open_opens_it_to_take_back(self):
        self.write_ledger(int(time.time()) + 3600)
        self.secrets["telegram"] = b"kept"
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(self.telegram._logged_out)
        self.assertEqual(self.client.deleted(), [[7, 8, 11], [3]])
        self.assertTrue(self.client.logged_out)

    def test_a_removed_computer_whose_clock_is_ahead_takes_back_too(self):
        self.write_ledger(int(time.time()) + 3600)  # to come, though it's over by this computer's clock
        self.secrets["telegram"] = b"kept"
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""
        with patch.object(self.telegram, "_new_client", return_value=self.client), \
                patch.object(tg, "time", SimpleNamespace(time=lambda: time.time() + 7200, monotonic=time.monotonic)):
            self.go(self.telegram._logged_out)  # no list of dawqol.com's, so Telegram says what time it is
        self.assertEqual(self.client.deleted(), [[7, 8, 11], [3]])
        self.assertTrue(self.client.logged_out)

    def test_telegram_not_saying_what_time_it_is_doesnt_keep_the_login_shut(self):
        """It may open for the last time: what's on the schedule would go out, and the login stay."""
        self.write_ledger(int(time.time()) + 3600)
        self.secrets["telegram"] = b"kept"
        self.client.refuse[functions.help.GetConfigRequest] = errors.FloodWaitError(None, 600)
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(self.telegram._logged_out)
        self.assertEqual((self.client.refuse, self.client.deleted(), self.client.logged_out), ({}, [[7, 8, 11], [3]], True))

    def test_a_dawqol_login_that_ended_while_telegram_was_away_ends_its_telegram_login_once_it_answers(self):
        self.write_ledger(int(time.time()) + 3600)
        kept = tg.kept_secret("kept", self.telegram._keys)
        self.secrets["telegram"] = kept
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""  # removed on the dashboard
        self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})  # what use("") does first

        async def away():
            raise OSError("Telegram can't be reached")

        with patch.object(self.telegram, "_new_client", return_value=self.client):
            with patch.object(self.client, "connect", away):
                self.go(self.telegram._logged_out)
            # Nothing forgotten: Telegram still has dawqol's session, and the messages on its schedule
            self.assertEqual((self.client.logged_out, self.client.deleted(), self.secrets), (False, [], {"telegram": kept}))
            self.assertTrue(self.noted() and self.kept())
            self.assertFalse(self.telegram.report["linked"])
            self.telegram._token = "token"  # logged in to dawqol again meanwhile: its looks wait for that login to end
            self.go(self.telegram._look)
            self.assertEqual((self.asked, self.client.deleted()), ([], []))
            self.go(self.telegram._end_later)  # the next try: Telegram answers now
        self.assertEqual(self.client.deleted(), [[7, 8, 11], [3]])
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.secrets, self.kept(), self.noted(), self.asked), ({}, [], {}, []))
        self.assertFalse((self.home / "telegram-ending.json").exists())

    def test_what_a_removed_computer_takes_back_dawqol_hears_with_the_login_that_ended(self):
        self.write_ledger(int(time.time()) + 3600)
        self.telegram._waiting().clear()
        self.secrets["telegram"] = b"kept"
        self.down.add("/connect/telegram/done")  # dawqol.com is away just then

        async def removed():
            self.telegram.use("")
            await asyncio.sleep(0)
            await self.telegram._leave_task

        self.go(removed)
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.secrets, self.ending() is None, self.telegram.report["problem"]), ({"telegram-before": b"token"}, False, ""))
        self.start_again(token="another", opened=False)  # logged in to dawqol again by then
        self.down.clear()
        with patch.object(self, "request", wraps=self.request) as asked:
            self.telegram._request = asked
            self.go(self.telegram._end_later)
        self.assertEqual([call.args[3] for call in asked.call_args_list], ["token"])
        self.assertEqual([(result["state"], result["ids"]) for result in self.reported()], [("gone", [7, 8]), ("gone", [3])])
        self.assertEqual((self.secrets, self.kept(), self.ending()), ({}, [], None))

    def test_out_of_time_the_rest_is_taken_back_later(self):
        real, known = self.client.get_dialogs, self.client.known

        async def slow_dialogs(limit=None):
            await asyncio.sleep(60)

        for last in (False, True):  # removed on the dashboard, or uninstalling
            self.client = FakeTelegram()
            self.client.known, self.client.get_dialogs = {}, slow_dialogs
            self.start_again()
            self.write_ledger(int(time.time()) + 3600)
            self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
            self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})
            # This computer went to sleep in the middle of it, or the account is huge
            self.go(lambda last=last: self.telegram._end_kept(time.monotonic() + tg.END_SECONDS + 0.2, "token", last))
            # Logged out now, what's on the schedule would stay there for good. Only uninstalling has no later
            self.assertEqual((self.client.logged_out, "telegram" in self.secrets, self.ending() is None), (last, not last, last))
            if not last:
                self.client.known, self.client.get_dialogs = known, real
                with patch.object(self.telegram, "_new_client", return_value=self.client):
                    self.go(self.telegram._end_later)
                self.assertEqual((self.client.deleted(), self.client.logged_out, self.secrets), ([[7, 8, 11], [3]], True, {}))

    def test_a_dawqol_login_that_dawqol_doesnt_know_any_more_is_the_end_of_telling(self):
        self.write_ledger(int(time.time()) + 3600)
        self.secrets.update({"telegram": b"kept", "telegram-before": b"token"})
        self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})
        self.replies["/connect/telegram/done"] = 401
        self.go(self.telegram._end_later)
        self.assertEqual((self.secrets, self.kept(), self.ending()), ({}, [], None))

    def test_unlinked_while_telegram_is_away_it_logs_out_once_it_answers(self):
        self.secrets["telegram"] = kept = tg.kept_secret("kept", self.telegram._keys)
        self.work["linked"] = False
        for trouble in (errors.FloodWaitError(None, capture=300), ValueError("Request was unsuccessful 4 time(s)"),
                        ConnectionError("Connection to Telegram failed 3 time(s)")):
            self.start_again()
            self.client.refuse[functions.auth.LogOutRequest] = trouble
            self.assertEqual(self.sync(), [])
            self.assertEqual((self.client.logged_out, self.secrets), (False, {"telegram": kept}))  # or the login would stay on the account
            self.assertEqual(self.ending(), {"drop": [], "account": None, "noted": False, "kept": False})
            with patch.object(self.telegram, "_new_client", return_value=self.client):
                self.go(self.telegram._end_later)
            self.assertEqual((self.client.logged_out, self.secrets, self.ending()), (True, {}, None))
            self.client.logged_out, self.secrets["telegram"] = False, kept

    def test_a_telegram_login_ended_from_the_phone_meanwhile_is_the_end_of_it_too(self):
        self.write_ledger(int(time.time()) + 3600)
        self.secrets["telegram"] = b"kept"
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""
        self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})

        async def ended():
            raise errors.AuthKeyUnregisteredError(None)

        with patch.object(self.telegram, "_new_client", return_value=self.client), patch.object(self.client, "get_me", ended):
            self.go(self.telegram._end_later)
        self.assertEqual((self.secrets, self.kept(), self.noted()), ({}, [], {}))  # nothing left to take back or log out
        self.assertEqual(self.asked, [])  # and no dawqol login to tell
        self.assertFalse((self.home / "telegram-ending.json").exists())

    def test_a_login_ended_from_the_phone_forgets_what_was_noted(self):
        self.work["messages"] = [message(files=())]
        self.sync()
        self.assertTrue(self.noted())
        self.client.refuse[functions.messages.SendMessageRequest] = errors.AuthKeyUnregisteredError(None)
        self.work["messages"] = [message(peer="-1001234", files=())]
        self.sync()
        self.assertEqual(self.noted(), {})  # none of it can be taken back from here now
        self.assertFalse(self.telegram.report["linked"])

    def test_its_notes_are_on_the_disk_before_they_take_the_older_ones_place(self):
        """Else a power cut right after that can leave one full of zeros, and without the tries a message could go out twice."""
        telegram, coming, on_disk = self.telegram, int(self.telegram._now()) + 3600, {}

        def keep(number):
            telegram._tries, telegram._unreported = [{"at": number}], [{"account": number}]
            telegram._ledger = {"1": {f"{number}:9:555": {"peer": "555", "ids": [number], "at": coming}}}
            telegram._keep_tries()
            telegram._keep_waiting()
            telegram._keep_ledger()
            telegram._end({"drop": [number]})

        def look(path):
            on_disk[path.stem] = path.read_text(encoding="utf-8") != path.with_suffix(".json").read_text(encoding="utf-8")  # the older one is still in its place

        keep(1)
        with patch.object(tg, "put_on_disk", look, create=True):
            keep(2)
        self.assertEqual(on_disk, dict.fromkeys(("telegram-tries", "telegram-results", "telegram-ledger", "telegram-ending"), True))


class OpenTest(Harness):
    def setUp(self):
        super().setUp()
        self.made = []
        patcher = patch.object(self.telegram, "_new_client", side_effect=lambda session="", updates=False: self.made.append(session) or self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_connection_telethon_gave_up_on_is_opened_again(self):
        self.secrets["telegram"] = b"kept"
        self.client.connected = False
        self.go(self.telegram._look)
        self.assertEqual(self.made, ["kept"])
        self.assertTrue(self.client.connected)
        self.assertIn(("GET", "/connect/telegram?account=1"), self.asked)

    def test_a_kept_login_counts_as_linked_while_it_opens_again(self):
        self.secrets["telegram"] = b"kept"
        self.client.connected = False
        seen = []

        async def slow():
            seen.append(self.telegram.report["linked"])  # the page mustn't think it was logged out meanwhile
            self.client.connected = True

        with patch.object(self.client, "connect", slow):
            self.go(self.telegram._look)
        self.assertEqual((seen, self.telegram.report["linked"]), ([True], True))
        self.client.refuse[functions.messages.SendMultiMediaRequest] = errors.AuthKeyUnregisteredError(None)
        self.work["messages"] = [message()]
        self.sync()
        self.assertFalse(self.telegram.report["linked"])  # ended by Telegram: not linked any more

    def test_telegram_in_trouble_while_opening_is_only_a_problem_for_now(self):
        self.telegram._client = None
        self.secrets["telegram"] = b"kept"

        async def trouble():
            raise ValueError("Request was unsuccessful 3 time(s)")

        with patch.object(self.client, "connect", trouble):
            self.go(self.telegram._look)
        # Still linked here, with a problem: the page says that, not that it was logged out
        self.assertEqual((self.telegram.report["linked"], self.telegram.report["problem"]), (True, "Can’t reach Telegram from this computer"))
        self.assertEqual(self.secrets, {"telegram": b"kept"})

    def test_logging_out_waits_for_a_look_halfway_through(self):
        self.work["messages"] = [message(), message(peer="-1001234")]
        self.secrets["telegram"] = b"kept"

        async def both():
            sync = asyncio.ensure_future(self.telegram._sync())
            await asyncio.sleep(0)
            await self.telegram._log_out()  # what a linking dawqol.com didn't take starts: after the look, not in the middle of it
            await sync

        self.go(both)
        self.assertEqual([result["state"] for result in self.reported()], ["scheduled", "scheduled"])
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.telegram.report["linked"], self.secrets), (False, {}))

    def test_a_log_out_telegram_didnt_take_still_disconnects(self):
        self.client.log_out_answer = False
        self.go(self.telegram._log_out)
        self.assertEqual((self.client.disconnects, self.telegram.report["linked"]), (1, False))


class LeaveTest(Harness):
    def setUp(self):
        super().setUp()
        self.leave = {"result": "left", "drop": [{"key": "5:9:555", "peer": "555", "ids": [7, 8]}], "telegram": {"api_id": 1, "api_hash": "0" * 32}}

    def request(self, method, path, body, token):
        self.assertEqual(token, "old-token")  # the dawqol login that's about to end
        if path in self.down:
            raise OSError("dawqol.com is away")
        reply = self.replies.get(path, self.leave if path == "/connect/telegram/leave" else {"count": 1})
        if isinstance(reply, int):
            raise refused(reply)
        self.posts.append((path, body))
        return reply

    def leave_now(self, seconds=30):
        self.go(lambda: self.telegram._leave("old-token", time.monotonic() + seconds))

    def test_logging_out_of_dawqol_takes_back_what_is_scheduled_then_logs_out_of_telegram(self):
        self.secrets["telegram"] = b"kept"
        (self.home / "telegram-results.json").write_text(json.dumps([{"account": 1, "result": {"key": "4:9:555", "state": "scheduled"}}]), encoding="utf-8")
        self.telegram._token = ""
        self.leave_now()
        self.assertEqual([path for path, _ in self.posts], ["/connect/telegram/done", "/connect/telegram/leave", "/connect/telegram/done"])
        self.assertEqual(self.posts[1][1], {"account": 1})
        self.assertEqual(self.posts[2][1]["results"], [{"key": "5:9:555", "state": "gone", "ids": [7, 8]}])
        self.assertEqual(self.client.kinds(), ["DeleteScheduledMessagesRequest"])
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.telegram.report["linked"], self.secrets), (False, {}))

    def test_uninstalling_opens_the_kept_login_with_the_keys_from_dawqol(self):
        self.telegram._client, self.telegram._keys, self.telegram._account_id, self.telegram._token = None, None, None, ""
        self.secrets["telegram"] = b"kept"
        with patch.object(self.telegram, "_new_client", return_value=self.client) as made:
            self.leave_now()
        self.assertEqual(made.call_args.args, ("kept",))
        # Asked again once it knew the account: the list is that account's, also when it isn't the linked one
        self.assertEqual(self.posts[:2], [("/connect/telegram/leave", {"account": None}), ("/connect/telegram/leave", {"account": 1})])
        self.assertEqual(self.posts[2][1], {"account": 1, "results": [{"key": "5:9:555", "state": "gone", "ids": [7, 8]}]})
        self.assertEqual(self.client.kinds(), ["DeleteScheduledMessagesRequest"])
        self.assertTrue(self.client.logged_out)
        self.assertEqual(self.secrets, {})

    def test_a_dawqol_login_that_ended_before_the_welcome_still_opens_the_kept_login(self):
        keys = self.telegram._keys
        self.telegram._client, self.telegram._keys, self.telegram._account_id = None, None, None  # removed while this computer was off
        self.secrets["telegram"] = tg.kept_secret("kept", keys)
        (self.home / "telegram-ledger.json").write_text(json.dumps({"1": {"5:9:555": {"peer": "555", "ids": [7], "at": int(time.time()) + 3600}}}),
                                                         encoding="utf-8")
        self.telegram._ledger = None
        with patch.object(self.telegram, "_new_client", return_value=self.client) as made:
            self.go(self.telegram._logged_out)
        self.assertEqual((made.call_args.args, self.telegram._keys), (("kept",), keys))
        self.assertEqual(self.client.deleted(), [[7]])
        self.assertTrue(self.client.logged_out)
        self.assertEqual(self.secrets, {})

    def test_a_look_that_held_on_past_the_wait_still_leaves_time_to_take_back_what_was_noted(self):
        (self.home / "telegram-ledger.json").write_text(json.dumps({"1": {"5:9:555": {"peer": "555", "ids": [7], "at": int(time.time()) + 3600}}}),
                                                         encoding="utf-8")
        self.telegram._ledger = None
        self.replies["/connect/telegram/leave"] = 502  # dawqol.com can't say, but it hears: what this computer noted goes

        async def held_on():
            async with self.telegram._lock:  # a look whose last request took long
                leaving = asyncio.ensure_future(self.telegram._leave("old-token", time.monotonic() + 0.2))
                await asyncio.sleep(0.4)  # past leave()'s wait
            await leaving

        self.go(held_on)
        self.assertEqual(self.client.deleted(), [[7]])
        self.assertTrue(self.client.logged_out)

    def quit_while_leaving(self, dialogs):
        """Log out in the tray, and Quit a moment later, while the whole chat list loads (dialogs)."""
        self.secrets["telegram"] = b"kept"
        self.client.known = {}  # a fresh login knows no chats
        self.client.get_dialogs = dialogs

        async def quit_halfway():
            leaving = asyncio.ensure_future(self.telegram._leave("old-token", time.monotonic() + 300))
            await asyncio.sleep(0.2)
            self.telegram._stopping.set()  # what stop() does
            self.telegram._stop.set()
            await asyncio.wait_for(leaving, tg.END_SECONDS + 2)

        self.go(quit_halfway)

    def test_quitting_while_leaving_leaves_the_rest_to_the_next_start(self):
        real = self.client.get_dialogs

        async def slow_dialogs(limit=None):
            await asyncio.sleep(60)

        with patch.object(tg, "END_SECONDS", 2):
            self.quit_while_leaving(slow_dialogs)
        # Logged out now, what's on the schedule would stay there for good, and go out
        self.assertEqual((self.client.logged_out, self.client.deleted()), (False, []))
        self.assertEqual(self.ending(), {"drop": self.leave["drop"], "account": 1, "noted": False, "kept": False})
        self.client.get_dialogs, self.client.later = real, {555: types.InputPeerUser(555, 1)}
        self.start_again(token="")
        self.posts.clear()
        self.go(self.telegram._end_later)
        self.assertEqual(self.client.deleted(), [[7, 8]])
        self.assertTrue(self.client.logged_out)
        self.assertEqual(self.posts, [("/connect/telegram/done", {"account": 1, "results": [{"key": "5:9:555", "state": "gone", "ids": [7, 8]}]})])
        self.assertEqual((self.secrets, self.ending()), ({}, None))

    def test_quitting_while_leaving_gives_it_a_few_seconds(self):
        real = self.client.get_dialogs

        async def most_chat_lists(limit=None):
            await asyncio.sleep(0.6)
            self.client.known[555] = types.InputPeerUser(555, 1)
            return await real(limit)

        self.quit_while_leaving(most_chat_lists)
        self.assertEqual(self.client.deleted(), [[7, 8]])
        self.assertTrue(self.client.logged_out)
        self.assertEqual((self.secrets, self.ending()), ({}, None))

    def test_without_a_telegram_login_there_is_nothing_to_do(self):
        self.telegram._client = None
        self.leave_now()
        self.assertEqual(self.posts, [])

    def test_without_a_telegram_login_what_dawqol_didnt_hear_goes_with_the_login(self):
        self.telegram._client = None
        (self.home / "telegram-results.json").write_text(json.dumps([{"account": 1, "result": {"key": "4:9:555", "state": "sent"}}]), encoding="utf-8")
        self.replies["/connect/telegram/done"] = 502
        self.leave_now()
        self.assertEqual(self.kept(), [])  # another login mustn't bring it

    def test_a_chats_messages_are_taken_back_in_one_request(self):
        self.leave["drop"] = [{"key": "5:9:555", "peer": "555", "ids": [7, 8]}, {"key": "5:9:-1001234", "peer": "-1001234", "ids": [3]},
                              {"key": "6:9:555", "peer": "555", "ids": [9]}]
        self.secrets["telegram"] = b"kept"
        self.leave_now()
        self.assertEqual(self.client.deleted(), [[7, 8, 9], [3]])
        self.assertEqual([result["key"] for result in self.posts[-1][1]["results"]], ["5:9:555", "6:9:555", "5:9:-1001234"])

    def test_leaving_when_dawqol_cant_say_takes_back_only_what_it_doesnt_count_on(self):
        coming = int(time.time()) + 3600
        # 401: this dawqol login is gone, and removing the computer handed out again all it put there. 502, 507: what
        # dawqol.com listed, and what it never heard. No list, but it hears what's taken back: all that was noted.
        # Away: dawqol.com counts on what it heard as on the schedule, so that goes out as its history will say
        for trouble, deleted in ((401, [[7, 8, 11], [3]]), (502, [[7, 8, 11]]), (507, [[7, 8, 11]]), ("offline", [[11]]),
                                 ("no list", [[7, 8], [3]])):
            with self.subTest(trouble=trouble):
                self.client = FakeTelegram()
                self.start_again()
                self.telegram._end(None)
                self.secrets.clear()
                self.secrets["telegram"] = b"kept"
                LedgerTest.write_ledger(self, coming)
                self.replies, self.down, self.posts = {}, set(), []
                if trouble == "offline":
                    self.down = {"/connect/telegram/done", "/connect/telegram/leave"}
                elif trouble == "no list":  # what wasn't heard got there, but no list came back
                    self.replies["/connect/telegram/leave"] = 502
                elif trouble == 401:
                    self.replies["/connect/telegram/done"] = self.replies["/connect/telegram/leave"] = 401
                else:
                    self.replies["/connect/telegram/done"] = trouble
                self.leave_now()
                self.assertEqual(self.client.deleted(), deleted)  # one request for each chat
                self.assertTrue(self.client.logged_out)
                self.assertEqual(self.noted(), {})
                if trouble in (502, 507, "offline"):  # it didn't hear what was taken back yet, so that stays to be told
                    self.assertEqual((self.secrets, self.ending()), ({"telegram-before": b"old-token"}, {
                        "drop": [], "account": None, "noted": False, "kept": False}))
                    self.replies, self.down, self.posts = {}, set(), []
                    self.start_again(token="", opened=False)
                    self.go(self.telegram._end_later)
                    self.assertEqual([item for _, body in self.posts if body["account"] == 1 for item in body["results"]][-1]["state"], "gone")
                self.assertEqual((self.secrets, self.kept(), self.ending()), ({}, [], None))

    def test_logging_out_while_telegram_is_away_ends_its_login_once_it_answers(self):
        self.telegram._client, self.telegram._account_id = None, None
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)

        async def away():
            raise OSError("Telegram can't be reached")

        with patch.object(self.telegram, "_new_client", return_value=self.client), patch.object(self.client, "connect", away):
            self.leave_now()
        self.assertEqual([path for path, _ in self.posts], ["/connect/telegram/leave"])  # it said what to take back
        # Nothing forgotten: Telegram still has dawqol's session, and the messages on its schedule
        self.assertEqual((self.client.logged_out, self.client.deleted()), (False, []))
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("kept", self.telegram._keys), "telegram-before": b"old-token"})
        self.assertFalse(self.telegram.report["linked"])
        self.posts.clear()
        later = tg.Telegram(request=self.request, fetch=self.fetch)  # the next start, with the dawqol login gone
        self.telegram = later
        with patch.object(later, "_new_client", return_value=self.client):
            self.go(later._end_later)
        self.assertEqual(self.client.deleted(), [[7, 8]])  # what dawqol.com listed
        self.assertTrue(self.client.logged_out)
        # Nothing to ask, but dawqol.com hears what was taken back, or its history would say it went out
        self.assertEqual(self.posts, [("/connect/telegram/done", {"account": 1, "results": [{"key": "5:9:555", "state": "gone", "ids": [7, 8]}]})])
        self.assertEqual((self.secrets, self.ending()), ({}, None))

    def test_what_dawqol_listed_is_written_before_telegram_opens(self):
        self.telegram._client, self.telegram._account_id = None, None
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
        seen = []

        async def connect():  # this computer may be off before this comes to an end
            seen.append(self.ending())

        with patch.object(self.telegram, "_new_client", return_value=self.client), patch.object(self.client, "connect", connect):
            self.leave_now()
        self.assertEqual(seen, [{"drop": self.leave["drop"], "account": None, "noted": False, "kept": False}])

    def test_what_to_take_back_is_asked_later_when_dawqol_couldnt_say(self):
        coming = int(time.time()) + 3600
        for reply, deleted in ((self.leave, [[7, 8]]), (401, [[21]])):  # 401: removed meanwhile, so all it noted was handed out again
            self.client = FakeTelegram()
            self.start_again(opened=False)
            self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
            (self.home / "telegram-ledger.json").write_text(json.dumps({"1": {"9:9:555": {"peer": "555", "ids": [21], "at": coming}}}), encoding="utf-8")
            self.down = {"/connect/telegram/leave", "/connect/telegram/done"}  # no internet at all

            async def away():
                raise OSError("Telegram can't be reached")

            with patch.object(self.telegram, "_new_client", return_value=self.client), patch.object(self.client, "connect", away):
                self.leave_now()
            self.assertEqual(self.ending(), {"drop": [], "account": None, "noted": False, "kept": True})
            self.down, self.replies["/connect/telegram/leave"] = set(), reply
            self.posts.clear()
            self.start_again(token="", opened=False)
            with patch.object(self.telegram, "_new_client", return_value=self.client):
                self.go(self.telegram._end_later)
            self.assertEqual(self.client.deleted(), deleted)
            self.assertEqual([result["ids"] for result in self.reported()], deleted)
            self.assertEqual((self.client.logged_out, self.secrets, self.ending()), (True, {}, None))

    def test_cut_short_before_dawqol_said_what_to_take_back_it_asks_later(self):
        async def no_answer(token):
            await asyncio.sleep(60)

        async def quit_meanwhile(leaving):  # or this computer fell asleep, and the time is up once it's awake again
            leaving = asyncio.ensure_future(leaving)
            await asyncio.sleep(0.1)
            self.telegram._stopping.set()
            self.telegram._stop.set()
            await leaving

        self.secrets["telegram"] = kept = tg.kept_secret("kept", self.telegram._keys)
        for job in (lambda: self.telegram._leave("old-token", time.monotonic() + 300), lambda: self.telegram._end_later()):
            with patch.object(tg, "END_SECONDS", 0.2), patch.object(self.telegram, "_leaving", no_answer), \
                    patch.object(self.telegram, "_new_client", return_value=self.client):
                self.go(lambda job=job: quit_meanwhile(job()))
            self.assertEqual((self.client.logged_out, self.secrets), (False, {"telegram": kept, "telegram-before": b"old-token"}))
            self.assertEqual(self.ending(), {"drop": [], "account": None, "noted": False, "kept": True})
            self.start_again(token="", opened=False)
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(self.telegram._end_later)
        self.assertEqual((self.client.deleted(), self.client.logged_out, self.secrets), ([[7, 8]], True, {}))

    def test_telegrams_own_trouble_puts_the_rest_off(self):
        for request, deleted in ((DELETE, 2), (functions.auth.LogOutRequest, 1)):
            self.client = FakeTelegram()
            self.start_again()
            self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
            self.client.refuse[request] = ValueError("Request was unsuccessful 4 time(s)")  # as Telethon says it
            self.leave_now()
            self.assertFalse(self.client.logged_out)
            self.assertIn("telegram", self.secrets)
            with patch.object(self.telegram, "_new_client", return_value=self.client):
                self.go(self.telegram._end_later)
            self.assertEqual((self.client.logged_out, len(self.client.deleted()), self.secrets), (True, deleted, {}))

    def test_uninstalling_while_dawqol_is_away_asks_it_once(self):
        self.telegram._client, self.telegram._account_id = None, None
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
        self.down = {"/connect/telegram/leave", "/connect/telegram/done"}
        asked, request = [], self.telegram._request
        self.telegram._request = lambda method, path, body, token: asked.append(path) or request(method, path, body, token)
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(lambda: self.telegram._leave("old-token", time.monotonic() + 30, last=True))
        self.assertEqual(asked, ["/connect/telegram/leave", "/connect/telegram/done"])  # not again: each may take half a minute
        self.assertTrue(self.client.logged_out)

    def test_uninstalling_while_telegram_is_away_leaves_nothing_behind(self):
        self.telegram._client, self.telegram._account_id = None, None
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)

        async def away():
            raise OSError("Telegram can't be reached")

        with patch.object(self.telegram, "_new_client", return_value=self.client), patch.object(self.client, "connect", away):
            self.go(lambda: self.telegram._leave("old-token", time.monotonic() + 30, last=True))
        self.assertEqual((self.client.logged_out, self.secrets), (False, {}))  # no later try: the privacy page says what's left
        self.assertFalse((self.home / "telegram-ending.json").exists())

    def test_uninstalling_logs_out_in_time_however_far_taking_back_got(self):
        self.telegram._client, self.telegram._keys, self.telegram._account_id, self.telegram._token = None, None, None, ""  # uninstalling
        self.secrets["telegram"] = b"kept"
        self.client.known = {}  # a fresh login knows no chats

        async def slow_dialogs(limit=None):
            self.client.calls.append(("dialogs", limit))
            await asyncio.sleep(60)  # a big account's chat list, or a wait Telethon sleeps through

        self.client.get_dialogs = slow_dialogs
        started = time.monotonic()
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(lambda: self.telegram._leave("old-token", time.monotonic() + tg.END_SECONDS + 1, last=True))
        self.assertLess(time.monotonic() - started, tg.END_SECONDS + 1)
        self.assertEqual(self.client.kinds(), [])
        self.assertTrue(self.client.logged_out)
        self.assertEqual(self.secrets, {})

    def test_quitting_halfway_through_leaving_ends_the_telegram_login_at_the_next_start(self):
        kept = tg.kept_secret("kept", self.telegram._keys)
        self.secrets["telegram"] = kept
        (self.home / "telegram-results.json").write_text(json.dumps([{"account": 1, "result": {"key": "4:9:555", "state": "sent"}}]), encoding="utf-8")
        self.replies["/connect/telegram/done"] = 502  # dawqol.com away: what it didn't hear still waits
        self.client.known = {}

        async def slow_dialogs(limit=None):
            await asyncio.sleep(60)

        self.client.get_dialogs = slow_dialogs

        async def quit_halfway():
            leaving = asyncio.ensure_future(self.telegram._leave("old-token", time.monotonic() + 300))
            await asyncio.sleep(0.2)
            leaving.cancel()  # what quitting does to it when even logging out hangs: the thread's loop ends
            with self.assertRaises(asyncio.CancelledError):
                await leaving

        self.go(quit_halfway)
        # Not dropped without logging out: the login, and what's left to take back, stay for the next start
        self.assertEqual((self.secrets, self.client.logged_out), ({"telegram": kept, "telegram-before": b"old-token"}, False))
        self.posts.clear()
        self.replies.clear()
        started = FakeTelegram()
        self.telegram = tg.Telegram(request=self.request, fetch=self.fetch)  # the next start, with the dawqol login gone
        with patch.object(self.telegram, "_new_client", return_value=started):
            self.go(self.telegram._end_later)
        self.assertEqual(started.deleted(), [[7, 8]])  # what dawqol.com listed
        self.assertTrue(started.logged_out)
        self.assertEqual([(result["key"], result["state"]) for result in self.reported()], [("4:9:555", "sent"), ("5:9:555", "gone")])
        self.assertEqual((self.secrets, self.kept(), self.noted()), ({}, [], {}))  # the next dawqol login won't bring them


class ChatsTest(Harness):
    def test_people_groups_and_the_channels_it_may_post_in(self):
        posts = types.ChatAdminRights(post_messages=True)
        found = [(1, "Olek", types.User(id=1, is_self=True)), (555, "Maya", types.User(id=555, first_name="Maya", username="maya_beats")),
                 (5, "Some bot", types.User(id=5, bot=True)), (6, "Deleted", types.User(id=6, deleted=True)),
                 (777000, "Telegram", types.User(id=777000, support=True)),
                 (-42, "Old group", types.Chat(id=42, title="Old group", photo=None, participants_count=3, date=None, version=1)),
                 (-43, "Left group", types.Chat(id=43, title="Left group", photo=None, participants_count=3, date=None, version=1, left=True)),
                 (-1001234, "Loop Collective", types.Channel(id=1234, title="Loop Collective", photo=None, date=None, megagroup=True)),
                 (-1005, "My channel", types.Channel(id=5, title="My channel", photo=None, date=None, creator=True, username="mine")),
                 (-1006, "Their channel", types.Channel(id=6, title="Their channel", photo=None, date=None)),
                 (-1007, "Posting", types.Channel(id=7, title="Posting", photo=None, date=None, admin_rights=posts))]
        self.client.dialogs = [SimpleNamespace(id=peer, name=name, entity=entity) for peer, name, entity in found]
        self.go(self.telegram._chats)
        self.assertEqual(self.told, [{"type": "telegram", "step": "chats", "chats": [
            {"peer": "1", "name": "Saved Messages", "kind": "you", "detail": ""},
            {"peer": "555", "name": "Maya", "kind": "person", "detail": "@maya_beats"},
            {"peer": "-42", "name": "Old group", "kind": "group", "detail": ""},
            {"peer": "-1001234", "name": "Loop Collective", "kind": "group", "detail": ""},
            {"peer": "-1005", "name": "My channel", "kind": "channel", "detail": "@mine"},
            {"peer": "-1007", "name": "Posting", "kind": "channel", "detail": ""}]}])

    def test_a_login_ended_from_the_phone_is_said_when_the_chats_are_asked_for(self):
        async def ended():
            raise errors.AuthKeyUnregisteredError(None)

        self.secrets["telegram"] = b"kept"
        with patch.object(self.client, "get_me", ended):
            self.go(self.telegram._chats)
        self.assertEqual(self.told[-1]["why"], "Telegram ended dawqol’s login. Link it again under Accounts.")
        self.assertEqual((self.telegram.report["linked"], "telegram" in self.secrets), (False, False))
        self.assertIn(("/connect/telegram", {"lost": True}), self.posts)

    def test_without_a_link_it_says_so(self):
        self.telegram._client = None
        self.go(self.telegram._chats)
        self.assertEqual(self.told, [{"type": "telegram", "step": "chats", "chats": [], "why": "Link Telegram first"}])
        self.told.clear()
        self.telegram._kept = True  # kept, but the connection is reopening
        self.go(self.telegram._chats)
        self.assertEqual(self.told[0]["why"], "Telegram isn’t open on this computer right now. Try again in a minute.")


class LinkTest(Harness):
    def setUp(self):
        super().setUp()
        self.telegram._client, self.telegram._account_id = None, None
        self.login = FakeLogin()
        patcher = patch.object(self.telegram, "_new_client", side_effect=lambda session="", updates=False: self.login if updates else self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer_password(self, told):
        self.told.append(told)
        if told["step"] == "password":
            self.telegram._obey({"do": "password", "srp": {"A": b64(b"A" * 256), "M1": b64(b"M" * 32)}})

    def test_a_code_then_the_password_and_the_login_is_kept(self):
        self.telegram.tell = self.answer_password
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["qr", "qr", "password", "password", "linked"])
        self.assertEqual([told["url"][-2:] for told in self.told[:2]], ["A0", "A1"])  # renewed when it ran out
        self.assertEqual(self.login.timeouts, [tg.QR_SECONDS, tg.QR_SECONDS])  # not from this computer's clock
        self.assertEqual(self.told[0]["expires"], int(dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc).timestamp()))
        self.assertEqual((self.told[2]["hint"], self.told[2]["why"]), ("the usual", ""))
        self.assertEqual(self.told[2]["srp"], {"g": 3, "p": b64(b"\x01" * 256), "salt1": b64(b"s1"), "salt2": b64(b"s2"), "B": b64(b"\x02" * 256)})
        self.assertEqual(self.told[3]["why"], "That isn’t the password. Try again.")
        self.assertEqual([check.srp_id for check in self.login.checks], [SRP_ID, SRP_ID])  # its own number, never the page's
        self.assertEqual((self.login.checks[1].A, self.login.checks[1].M1), (b"A" * 256, b"M" * 32))
        self.assertEqual(self.login.logged_in.id, 1)
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("saved-session", self.telegram._keys)})
        self.assertIn(("/connect/telegram", {"account": {"id": 1, "name": "Olek", "username": "olek"}, "nonce": "one-time-code"}), self.posts)
        self.assertEqual(self.telegram.report, {"ready": True, "linked": True, "busy": False, "account": "Olek", "problem": ""})
        self.assertEqual(self.telegram._account_id, 1)

    def test_a_code_taken_just_as_its_wait_ran_out_still_links(self):
        self.login.waits = [asyncio.TimeoutError()]  # the phone took it a moment after the wait gave up
        user = types.User(id=1, first_name="Olek", username="olek")
        self.login.renewals = [types.auth.LoginTokenSuccess(authorization=types.auth.Authorization(user=user))]
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["qr", "linked"])
        self.assertEqual(self.login.logged_in, user)  # what Telethon's own wait() does with that answer
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("saved-session", self.telegram._keys)})

    def test_a_code_taken_just_then_by_an_account_with_a_password_asks_for_it(self):
        self.login.waits = [asyncio.TimeoutError()]
        self.login.renewals = [errors.SessionPasswordNeededError(None)]
        self.telegram.tell = self.answer_password
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["qr", "password", "password", "linked"])
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("saved-session", self.telegram._keys)})

    def test_a_code_taken_on_another_data_centre_moves_there_first(self):
        self.login.waits = [asyncio.TimeoutError()]
        self.login.renewals = [types.auth.LoginTokenMigrateTo(dc_id=4, token=b"T" * 30)]
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual(self.login.moved, [4])
        self.assertEqual([told["step"] for told in self.told], ["qr", "linked"])
        self.assertEqual(self.login.logged_in.id, 1)

    def test_a_new_link_is_newer_than_a_lost_login_dawqol_didnt_hear_about(self):
        self.telegram._lost_unsaid = True  # Telegram ended the login before, while dawqol.com couldn't be told
        self.login.waits = [types.User(id=1, first_name="Olek", username="olek")]  # scanned at once
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertFalse(self.telegram._lost_unsaid)
        self.posts.clear()
        self.go(self.telegram._look)
        self.assertNotIn(("/connect/telegram", {"lost": True}), self.posts)  # the new link isn't called broken
        self.assertTrue(self.telegram.report["linked"])

    def test_a_login_whose_last_step_telegram_never_answers_still_links(self):
        self.login.waits = [errors.SessionPasswordNeededError(None)]
        self.login.checks.append("the wrong one went before")

        async def lost(user):  # Telethon readying its client: the login itself is made already
            await asyncio.sleep(3600)

        self.login._on_login = lost
        self.telegram.tell = self.answer_password
        with patch.object(tg, "ASK_SECONDS", 0.1):
            self.go(self.telegram._link)
        self.assertEqual(self.told[-1]["step"], "linked")
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("saved-session", self.telegram._keys)})

    def test_telegram_not_answering_after_a_scan_doesnt_hold_up_linking(self):
        self.login.waits = []  # scanned, and Telethon's requests for the login hang

        async def link():
            await asyncio.wait_for(self.telegram._link(), 5)

        with patch.object(tg, "ASK_SECONDS", 0.05), patch.object(tg, "QR_SECONDS", 0.05), patch.object(tg, "LINK_MINUTES", 0):
            self.go(link)
        self.assertEqual(self.told[-1]["why"], "The code wasn’t scanned. Start again when you’re ready.")
        self.assertEqual(self.secrets, {})

    def test_the_kept_login_has_the_app_keys_and_old_ones_still_open(self):
        keys = {"api_id": 5, "api_hash": "f" * 32}
        self.assertEqual(tg.kept_login(tg.kept_secret("1AbC", keys)), ("1AbC", keys))
        self.assertEqual(tg.kept_login(b"1AbCdEf=="), ("1AbCdEf==", None))  # kept before 0.9.0: the session alone
        self.assertEqual(tg.kept_login(b"12"), ("12", None))

    def test_a_login_kept_before_0_9_0_is_kept_again_with_the_keys_once_open(self):
        self.secrets["telegram"] = b"old-session"
        self.go(lambda: self.telegram._open_kept(b"old-session"))  # with the keys the live connection said
        self.assertIs(self.telegram._client, self.client)
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("old-session", self.telegram._keys)})

    def test_the_pages_code_comes_with_the_link_command(self):
        codes = []

        async def link(nonce=""):
            codes.append(nonce)

        with patch.object(self.telegram, "_link", link):
            async def page():
                self.telegram._obey({"do": "link", "nonce": "abc"})
                await asyncio.sleep(0.01)

            self.go(page)
        self.assertEqual(codes, ["abc"])

    def test_a_linking_dawqol_doesnt_take_logs_out_again(self):
        self.login.waits = [errors.SessionPasswordNeededError(None)]
        self.login.checks.append("the wrong one went before")
        posted = []

        def request(method, path, body, token):
            posted.append(path)
            if path == "/connect/telegram":
                raise refused(403)
            return self.work

        self.telegram._request = request
        self.telegram.tell = self.answer_password
        self.go(lambda: self.telegram._link("old-code"))
        self.assertEqual(posted, ["/connect/telegram"])  # not tried again: that code is done
        self.assertEqual(self.told[-1], {"type": "telegram", "step": "failed", "why": "This linking ran out. Start again from the page."})
        self.assertEqual((self.secrets, self.telegram.report["linked"], self.client.logged_out), ({}, False, True))

    def test_too_many_wrong_passwords_say_how_long_to_wait(self):
        self.login.waits = [errors.SessionPasswordNeededError(None)]
        checks, asking = [], FakeLogin.__call__

        async def flooded(request):
            if isinstance(request, functions.auth.CheckPasswordRequest):
                checks.append(request)
                raise errors.FloodWaitError(None, capture=2 * 3600 + 300)
            return await asking(self.login, request)

        patcher = patch.object(FakeLogin, "__call__", lambda login, request: flooded(request))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.telegram.tell = self.answer_password
        self.go(self.telegram._link)
        self.assertEqual([told["step"] for told in self.told], ["qr", "password", "failed"])
        self.assertEqual(self.told[2]["why"], "Too many tries for now. Telegram asks you to wait 2 hours before trying again.")
        self.assertEqual((len(checks), self.secrets, self.telegram.report["linked"]), (1, {}, False))

    def test_something_unexpected_while_linking_still_tells_the_page(self):
        self.login.waits = [TypeError("an answer Telethon didn't expect")]
        self.go(self.telegram._link)
        self.assertEqual([told["step"] for told in self.told], ["qr", "failed"])
        self.assertEqual(self.told[1]["why"], "Linking stopped halfway. Try again.")
        self.assertIsNone(self.telegram._linking)

    def test_a_code_nobody_scans_runs_out(self):
        self.login.waits = [asyncio.TimeoutError()]
        with patch.object(tg, "LINK_MINUTES", -1):
            self.go(self.telegram._link)
        self.assertEqual([told["step"] for told in self.told], ["qr", "failed"])
        self.assertIn("wasn’t scanned", self.told[1]["why"])
        self.assertEqual((self.secrets, self.telegram.report["linked"]), ({}, False))

    def test_cancelling_from_the_page(self):
        self.login.waits = []

        async def page():
            self.telegram._obey({"do": "link"})
            await asyncio.sleep(0.1)
            self.telegram._obey({"do": "cancel"})
            await asyncio.sleep(0.1)

        self.go(page)
        self.assertEqual([told["step"] for told in self.told], ["qr", "cancelled"])
        self.assertIsNone(self.telegram._linking)

    def test_a_kept_login_that_isnt_open_is_ended_before_a_new_one_takes_its_place(self):
        self.login.waits = [types.User(id=1, first_name="Olek", username="olek")]
        self.secrets["telegram"] = kept = tg.kept_secret("kept", self.telegram._keys)
        self.work["linked"] = False  # unlinked on the page while Telegram couldn't be reached

        async def away():
            raise OSError("Telegram can't be reached")

        with patch.object(self.client, "connect", away):
            self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual(self.told, [{"type": "telegram", "step": "failed", "why": "Telegram can’t be reached from this computer right now"}])
        self.assertEqual(self.secrets, {"telegram": kept})  # nothing could end that one any more
        self.told.clear()
        self.client.refuse[functions.auth.LogOutRequest] = ConnectionError("Connection to Telegram failed 3 time(s)")
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["failed"])
        self.assertEqual((self.secrets, self.client.logged_out), ({"telegram": kept}, False))
        self.go(self.telegram._end_later)
        self.assertTrue(self.client.logged_out)
        self.told.clear()
        self.work["linked"] = True
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["qr", "linked"])

    def test_an_ending_that_couldnt_be_deleted_doesnt_end_the_next_login(self):
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
        self.telegram._client, self.telegram._account_id = self.client, 1
        self.work["linked"], unlink = False, Path.unlink

        def in_use(path, missing_ok=False):
            if path.name == "telegram-ending.json":
                raise PermissionError("used by another process")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", in_use):
            self.sync()  # unlinked on the page
        self.assertEqual((self.client.logged_out, self.secrets, self.ending() is None), (True, {}, False))
        self.work["linked"], self.login.waits = True, [types.User(id=1, first_name="Olek", username="olek")]
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["qr", "linked"])
        self.start_again()
        self.assertIsNone(self.telegram._ending())  # or the next start would log out of Telegram

    def test_linking_with_a_login_that_is_linked_already_says_so(self):
        self.login.waits = [types.User(id=1, first_name="Olek", username="olek")]  # it would be scanned at once
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual([told["step"] for told in self.told], ["linked"])

    def test_linking_waits_until_the_telegram_login_of_a_dawqol_login_before_has_ended(self):
        self.login.waits = [types.User(id=1, first_name="Olek", username="olek")]  # it would be scanned at once
        self.secrets["telegram"] = b"the one before"
        self.telegram._end({"drop": [], "account": None, "noted": True, "kept": False})  # Telegram couldn't be reached to end it
        self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual(self.told, [{"type": "telegram", "step": "failed",
                                      "why": "This computer is still logging out of the Telegram account it had before. Try again in a minute."}])
        self.assertEqual(self.secrets, {"telegram": b"the one before"})  # still there to end

    def scanned_as_telethon_does(self, user):
        """Telethon's own QRLogin.wait() once the code is scanned: it readies the client itself, not as best effort."""
        async def wait(code, timeout=None):
            return await self.login._on_login(user)

        return patch.object(FakeCode, "wait", wait)

    def test_a_login_is_kept_also_when_telethon_cant_ready_its_client_after_the_scan(self):
        user = types.User(id=1, first_name="Olek", username="olek")

        async def flooded(user):
            raise errors.FloodWaitError(None, capture=120)

        self.login._on_login = flooded
        with self.scanned_as_telethon_does(user):
            self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual(self.told[-1]["step"], "linked")
        self.assertEqual(self.secrets, {"telegram": tg.kept_secret("saved-session", self.telegram._keys)})

    def test_a_login_this_computer_couldnt_keep_is_ended_again_at_telegram(self):
        logged_out = []

        async def log_out():
            logged_out.append(True)
            return True

        def full(name, data):
            raise OSError(28, "No space left on device")

        self.login.log_out = log_out
        with self.scanned_as_telethon_does(types.User(id=1, first_name="Olek", username="olek")), patch.object(tg, "save_secret", full):
            self.go(lambda: self.telegram._link("one-time-code"))
        self.assertEqual(self.told[-1], {"type": "telegram", "step": "failed", "why": "This computer couldn’t keep the Telegram login. Try again."})
        self.assertEqual((logged_out, self.secrets), ([True], {}))  # not left on the account, where nothing here could end it

    def test_a_login_made_just_as_linking_is_cancelled_is_ended_again_at_telegram(self):
        logged_out = []

        async def log_out():
            logged_out.append(True)
            return True

        async def readying(user):
            await asyncio.sleep(3600)  # when the page cancels

        self.login.log_out, self.login._on_login = log_out, readying

        async def page():
            self.telegram._obey({"do": "link"})
            await asyncio.sleep(0.1)
            self.telegram._obey({"do": "cancel"})
            await asyncio.sleep(0.1)

        with self.scanned_as_telethon_does(types.User(id=1, first_name="Olek", username="olek")):
            self.go(page)
        self.assertEqual([told["step"] for told in self.told], ["qr", "cancelled"])
        self.assertEqual((logged_out, self.secrets), ([True], {}))

    def test_without_dawqols_app_keys_it_cant_start(self):
        self.telegram._keys = None
        self.go(self.telegram._link)
        self.assertEqual(self.told, [{"type": "telegram", "step": "failed", "why": "Telegram isn’t switched on at dawqol.com yet"}])


class LateTest(Clock):
    """A change whose files take long to upload, close to its time (dawqol.com offers changes until 120 s before)."""

    def slow_uploads(self, *seconds):
        real, takes = self.client.upload_file, list(seconds)

        async def upload(path, file_name, part_size_kb, progress_callback=None):
            self.now += takes.pop(0) if takes else 0
            return await real(path, file_name, part_size_kb, progress_callback)

        self.client.upload_file = upload

    def test_a_change_its_uploads_took_too_close_to_its_time_is_left_undone(self):
        for ahead, upload in ((130, 75), (70, 80)):  # within the margin after the upload, or past its time
            self.client.calls.clear()
            self.telegram._documents.clear()
            self.slow_uploads(upload)
            self.work["messages"] = [message(at=int(self.now) + ahead, files=(3,), replaces=[41, 42])]
            self.assertEqual(self.sync(), [])
            self.assertEqual(self.client.kinds(), ["UploadMediaRequest"])  # neither version sent now, nothing taken back

    def test_a_change_whose_files_were_uploaded_again_is_checked_again(self):
        self.client.refuse[functions.messages.SendMediaRequest] = errors.FileReferenceExpiredError(None)
        self.slow_uploads(0, 150)  # the second upload is the slow one
        self.work["messages"] = [message(at=int(self.now) + 200, files=(3,), replaces=[41])]
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.client.kinds(), ["UploadMediaRequest", "SendMediaRequest", "UploadMediaRequest"])

    def test_a_change_with_time_to_spare_goes_on_the_schedule(self):
        self.slow_uploads(30)
        self.work["messages"] = [message(at=int(self.now) + 130, files=(3,), replaces=[41])]
        result, gone = self.sync()
        self.assertEqual((result["state"], gone["state"]), ("scheduled", "gone"))
        self.assertEqual(self.client.deleted(), [[41]])


class CheckTest(Harness):
    def ended(self):
        async def get_me():
            self.asked_me += 1
            raise errors.AuthKeyUnregisteredError(None)

        self.asked_me = 0
        return patch.object(self.client, "get_me", get_me)

    def test_with_nothing_to_do_the_login_is_checked_now_and_then(self):
        with self.ended():
            self.sync()  # Telegram answered a moment ago: not asked again
            self.assertEqual((self.asked_me, self.telegram.report["linked"]), (0, True))
            self.telegram._checked = time.monotonic() - tg.CHECK_EVERY - 1
            self.sync()
        self.assertEqual((self.asked_me, self.telegram.report["linked"]), (1, False))
        self.assertIn(("/connect/telegram", {"lost": True}), self.posts)

    def test_telethon_says_an_ended_login_with_no_user(self):
        async def nobody():
            return None

        self.telegram._checked = time.monotonic() - tg.CHECK_EVERY - 1
        with patch.object(self.client, "get_me", nobody):
            self.sync()
        self.assertFalse(self.telegram.report["linked"])
        self.assertIn(("/connect/telegram", {"lost": True}), self.posts)
        self.posts.clear()
        self.secrets["telegram"] = tg.kept_secret("kept", self.telegram._keys)
        self.start_again(opened=False)  # also while it opens
        with patch.object(self.client, "get_me", nobody), patch.object(self.telegram, "_new_client", return_value=self.client):
            self.go(self.telegram._look)
        self.assertEqual((self.telegram.report["linked"], self.secrets), (False, {}))
        self.assertIn(("/connect/telegram", {"lost": True}), self.posts)

    def test_work_counts_as_a_check(self):
        self.telegram._checked = 0.0
        self.work["messages"] = [message()]
        self.sync()
        self.assertGreater(self.telegram._checked, time.monotonic() - 5)


class ThreadTest(Harness):
    def test_it_opens_the_kept_login_follows_dawqol_and_logs_out_with_it(self):
        self.telegram._client, self.telegram._token, self.telegram._keys, self.telegram._account_id = None, "", None, None
        self.secrets["telegram"] = b"kept"
        with patch.object(self.telegram, "_new_client", return_value=self.client) as made:
            self.telegram.start()
            self.addCleanup(self.telegram.stop)
            self.telegram.offer({"api_id": "1", "api_hash": "x"})  # not dawqol's keys: ignored
            self.telegram.use("token")
            time.sleep(0.2)
            self.assertEqual(self.asked, [])  # nothing without the keys
            self.telegram.offer({"api_id": 1, "api_hash": "0" * 32})
            wait_for(lambda: self.asked)
            self.assertEqual(made.call_args.args, ("kept",))
            self.assertEqual(self.asked, [("GET", "/connect/telegram?account=1")])
            self.assertEqual(self.telegram.report, {"ready": True, "linked": True, "busy": False, "account": "Olek", "problem": ""})
            self.telegram.command({"type": "telegram", "do": "sync"})
            wait_for(lambda: len(self.asked) == 2)
            self.telegram.use("")  # logged out of dawqol
            wait_for(lambda: self.client.logged_out and not self.secrets)
            self.assertFalse(self.telegram.report["linked"])

    def test_a_look_that_goes_wrong_doesnt_end_the_thread(self):
        self.telegram._client, self.telegram._token = None, ""
        looks = []

        async def look():
            looks.append(1)
            if len(looks) == 1:
                raise RuntimeError("something odd")

        with patch.object(self.telegram, "_look", look):
            self.telegram.start()
            self.addCleanup(self.telegram.stop)
            self.telegram.use("token")
            wait_for(lambda: len(looks) == 1)
            self.telegram.command({"type": "telegram", "do": "sync"})
            wait_for(lambda: len(looks) == 2)  # still there to look again

    def test_the_next_look_comes_sooner_while_telegram_may_have_a_message_unknown(self):
        wait, waits = asyncio.wait, []

        def waited(jobs, timeout=None, **more):
            waits.append(timeout)
            return wait(jobs, timeout=timeout, **more)

        for unsure, seconds in ((True, tg.EVERY / 4), (False, tg.EVERY)):
            waits.clear()
            self.start_again(token="", opened=False)
            with patch.object(asyncio, "wait", waited), patch.object(self.telegram, "_unsure", return_value=unsure):
                self.telegram.start()
                wait_for(lambda: waits)
                self.telegram.stop()
            self.assertEqual(waits[0], seconds)

    def test_quitting_while_a_dawqol_login_that_ended_is_taking_back_leaves_the_rest_to_the_next_start(self):
        self.telegram._client, self.telegram._account_id, self.telegram._token = None, None, ""
        self.secrets["telegram"] = b"kept"
        LedgerTest.write_ledger(self, int(time.time()) + 3600)
        self.client.known = {}  # a fresh login: the whole chat list comes first
        listing = threading.Event()

        async def slow_dialogs(limit=None):
            listing.set()
            await asyncio.sleep(60)

        self.client.get_dialogs = slow_dialogs
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.telegram.start()
            self.telegram.use("")  # removed on the dashboard
            self.assertTrue(listing.wait(5))
            started = time.monotonic()
            self.telegram.stop()  # Quit while it takes back
        self.assertLess(time.monotonic() - started, tg.END_SECONDS + 4)
        self.assertEqual((self.client.logged_out, list(self.secrets)), (False, ["telegram"]))
        self.assertEqual(self.ending(), {"drop": [], "account": None, "noted": True, "kept": False})
        self.assertTrue(self.noted())

    def test_a_start_ends_the_telegram_login_a_dawqol_login_before_left_behind_first(self):
        self.telegram._client, self.telegram._account_id, self.telegram._token, self.telegram._keys = None, None, "", None
        self.secrets["telegram"] = tg.kept_secret("kept", {"api_id": 1, "api_hash": "0" * 32})
        coming = int(time.time()) + 3600
        (self.home / "telegram-ledger.json").write_text(json.dumps({"1": {f"5:{coming}:555": {"peer": "555", "ids": [7], "at": coming}}}),
                                                         encoding="utf-8")
        (self.home / "telegram-ending.json").write_text(json.dumps({"drop": [], "account": None, "noted": True, "kept": False}), encoding="utf-8")
        with patch.object(self.telegram, "_new_client", return_value=self.client):
            self.telegram.start()  # no dawqol login, no welcome: the kept login has the keys
            self.addCleanup(self.telegram.stop)
            wait_for(lambda: self.client.logged_out)
            wait_for(lambda: not (self.home / "telegram-ending.json").exists())
        self.assertEqual((self.client.deleted(), self.secrets, self.asked), ([[7]], {}, []))

    def test_leave_waits_for_its_end_and_returns_when_not_running(self):
        started = time.monotonic()
        self.telegram.leave("token", wait=5)  # not started: nothing to wait for
        self.telegram._client = None
        self.telegram.start()
        self.addCleanup(self.telegram.stop)
        self.telegram.leave("token", wait=5)  # nothing kept: done at once
        self.assertLess(time.monotonic() - started, 2)


class AppTest(unittest.TestCase):
    """The tray's Log out and Quit (dawqol/app.py), with stand-ins for the rest of the loader."""

    def setUp(self):
        from dawqol import app

        self.app, self.events, self.release, test = app, [], threading.Event(), self
        patcher = patch.object(app, "forget_login")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.release.set)

        class Telegram:
            def leave(self, token, wait):
                test.events.append(("leave", token, wait))
                test.release.wait(8)  # taking back what dawqol put on Telegram's schedule
                test.events.append("left")

            def stop(self):
                test.events.append("telegram stopped")

        class Link:
            def hand_over(self):
                test.events.append("no more songs")

            def stop(self, log_out=False):
                test.events.append(("link stopped", log_out))

        def nothing(*_):
            pass

        self.loader = SimpleNamespace(_link=Link(), _token="old-token", _leaving=[], _login=None, telegram=Telegram(), keys=None, skins=None,
                                      fl_skins=None, downloads=None, folders=None, cleaner=None, monitor=None, installs=None, engine=SimpleNamespace(stop=nothing), stats=SimpleNamespace(stop=nothing), _configure=nothing, _refresh_tray=nothing,
                                      window=SimpleNamespace(show_startup=nothing, show_login=nothing, bring_to_front=nothing))
        self.loader._finish_leaving = lambda: app.Loader._finish_leaving(self.loader)

    def test_a_newer_loader_gets_the_downloaders_list(self):
        self.app.Loader.hand_over(self.loader)  # on a Mac there's no Downloader
        self.loader.downloads = SimpleNamespace(handing_over=False)
        self.app.Loader.hand_over(self.loader)
        self.assertTrue(self.loader.downloads.handing_over)

    def test_a_mac_looks_at_its_login_item_before_a_newer_one_takes_over(self):
        """Somebody may have taken it out while this version ran. The next one would take that for what an update did to it, and put it back."""
        looked = []
        with patch.object(self.app, "MAC", True), patch.object(self.app.autostart, "refresh", lambda: looked.append("login item")):
            self.app.Loader.hand_over(self.loader)
        with patch.object(self.app, "MAC", True), patch.object(self.app.autostart, "refresh", side_effect=OSError("no")):
            self.app.Loader.hand_over(self.loader)  # nothing keeps the newer one from taking over
        with patch.object(self.app.autostart, "refresh", lambda: looked.append("on Windows")):
            self.app.Loader.hand_over(self.loader)
        self.assertEqual(looked, ["login item"])

    def test_a_newer_loader_waits_until_the_running_one_has_quit(self):
        clock, busy = [0.0], self.app.QLocalSocket.LocalSocketError.UnknownSocketError

        class Socket:  # the running loader's, there until it has quit
            def connectToServer(self, name):
                pass

            def waitForConnected(self, ms):
                return clock[0] < 25

            def error(self):  # busy: its main thread is quitting, so the connections waiting there fill its pipe
                return busy if clock[0] < tg.SEND_SECONDS + 5 else gone  # a message on its way to Telegram gets its result first

            def abort(self):
                pass

        gone = self.app.QLocalSocket.LocalSocketError.ServerNotFoundError
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with patch.object(self.app, "QLocalSocket", Socket), patch.object(self.app, "time", fake_time):
            self.assertTrue(self.app.SingleInstance._wait_until_gone(SimpleNamespace(_name="dawqol-test")))
        self.assertGreaterEqual(clock[0], tg.SEND_SECONDS + 5)  # two at once would share their files and logins
        self.assertGreaterEqual(self.app.TAKE_OVER_SECONDS, self.app.QUIT_SECONDS + tg.STOP_SECONDS)

    def test_a_newer_loader_waits_as_long_as_the_running_one_can_take_to_quit(self):
        """Loader.stop() at its slowest: no thread or program of the real helpers ever ends, so each wait lasts as long as its own time
        limit, and a Log out is under way. It's counted from the helpers themselves, so that a new one's wait isn't forgotten."""
        import os
        import subprocess
        import test_login  # Qt without a screen, before PySide6 loads
        from unittest.mock import DEFAULT, MagicMock
        from dawqol import downloads, link, monitor_host
        from dawqol.config import Config

        qt = test_login.QApplication.instance() or test_login.QApplication([])
        pretended = ("DiscordPresence", "Plugin", "get_live", "get_fl", "get_window_lister")  # they'd reach Discord, the DAWs and the plugin's folders
        with patch.multiple(self.app, **{name: DEFAULT for name in pretended if hasattr(self.app, name)}):  # a Mac has no plugin
            loader = self.app.Loader(qt, has_tray=False)  # the rest is real
        waits = []

        def waited(seconds):
            waits.append(seconds)

        class Running:  # a program that doesn't end
            pid = 4_194_307  # no program on Windows or a Mac has this number

            def poll(self):
                return None

            def wait(self, timeout=None):
                waited(timeout)
                raise subprocess.TimeoutExpired("dawqol-test", timeout)

            def terminate(self):
                pass

            kill = terminate

        class Socket:  # to Audio Monitor's meters: what the loader says stays on its way, and nothing comes back
            def state(self):
                return monitor_host.QLocalSocket.LocalSocketState.ConnectedState

            def bytesToWrite(self):
                return 1

            def bytesAvailable(self):
                return 0

            def waitForBytesWritten(self, ms):
                waited(ms / 1000)

            waitForReadyRead = waitForBytesWritten

            def readAll(self):
                return SimpleNamespace(data=lambda: b"")

            def write(self, *_):
                pass

            flush = abort = write

        def ran(command, timeout=None, **_):  # taskkill and its like: nothing is started for real
            waited(timeout)
            raise subprocess.TimeoutExpired(command, timeout)

        loader._link = link.Link("token", Config(), MagicMock(), lambda config: None, lambda state: None)
        loader._leaving = [(threading.Thread(target=lambda: None), link.Link("token", Config(), MagicMock(), lambda config: None, lambda state: None))]
        loader.telegram._idle.clear()  # a message is on its way to Telegram
        loader.downloads._songs.append(downloads.Song(1, "youtube", "https://youtu.be/dawqol", step="loading", process=Running()))
        loader.monitor._exports._running, loader.monitor._exports._waiting = Running(), 1  # the Export check measures a render, and one more waits
        loader.monitor._child = monitor_host._Child(Running(), MagicMock(), 0.0)
        loader.monitor._child.socket = Socket()
        with patch.object(threading.Thread, "start", lambda thread: None):
            loader.installs.start()  # its thread is made only then
        with patch.object(threading.Thread, "is_alive", lambda thread: True), patch.object(threading.Thread, "join", lambda thread, timeout=None: waited(timeout)), \
                patch.object(threading.Event, "wait", lambda event, timeout=None: event.is_set() or waited(timeout)), \
                patch.object(threading.Condition, "wait_for", lambda condition, done, timeout=None: done() or waited(timeout)), \
                patch.object(subprocess, "run", ran), patch.object(subprocess, "Popen", side_effect=AssertionError("nothing may start")), \
                patch.object(os, "killpg", lambda group, sign: None, create=True), patch.object(time, "sleep", waited), \
                self.assertLogs("dawqol.monitor_host", "WARNING"):  # its meters don't end either
            self.app.Loader.stop(loader)
        self.assertNotIn("stop", loader.monitor._failing)  # Audio Monitor's stop() went all the way: it carries on past a mistake
        self.assertNotIn(None, waits)  # nothing waits without an end
        room = 10  # for what has no time limit: writing down the DAW stats and the Downloader's list, and the newer loader's own looks
        self.assertGreaterEqual(self.app.TAKE_OVER_SECONDS, sum(waits) + room, f"Loader.stop() can take {sum(waits):.2f} s: {waits}")

    def test_on_a_mac_a_newer_loader_waits_for_the_lock_not_the_socket(self):
        """Once 50 connections wait at a loader that's busy quitting, macOS refuses the next ones, and that looked like gone. Each loader
        holds a lock while it runs, which macOS takes away when it ends, however it ends."""
        clock, refused = [0.0], self.app.QLocalSocket.LocalSocketError.ConnectionRefusedError

        class Socket:  # refused all along: the queue is full
            def connectToServer(self, name):
                pass

            def waitForConnected(self, ms):
                return False

            def error(self):
                return refused

            def abort(self):
                pass

        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with patch.object(self.app, "QLocalSocket", Socket), patch.object(self.app, "time", fake_time), patch.object(self.app, "MAC", True):
            with patch.object(self.app, "_still_there", lambda: clock[0] < 40):
                self.assertTrue(self.app.SingleInstance._wait_until_gone(SimpleNamespace(_name="dawqol-test")))
            self.assertGreaterEqual(clock[0], 40)
            with patch.object(self.app, "_still_there", lambda: True):
                self.assertFalse(self.app.SingleInstance._wait_until_gone(SimpleNamespace(_name="dawqol-test")))  # it runs on

    def test_on_a_mac_a_loader_that_doesnt_answer_isnt_taken_for_gone(self):
        clock, listened, refused = [0.0], [], self.app.QLocalSocket.LocalSocketError.ConnectionRefusedError

        class Socket:
            def connectToServer(self, name):
                pass

            def waitForConnected(self, ms):
                return False

            def error(self):
                return refused

        instance = SimpleNamespace(_name="dawqol-test", _version="0.11.0", _running=None, _server=SimpleNamespace(listen=lambda name: listened.append(name) or True))
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"fcntl": SimpleNamespace(flock=lambda file, how: None, LOCK_EX=2)}), \
                patch.object(self.app, "data_dir", lambda: Path(folder)), patch.object(self.app, "QLocalSocket", Socket), patch.object(self.app, "time", fake_time), \
                patch.object(self.app, "MAC", True), patch.object(self.app, "_still_there", lambda: clock[0] < 30), \
                patch.object(self.app.system, "hold", lambda path: f"holds {Path(path).name}"), patch.object(self.app, "QLocalServer", SimpleNamespace(removeServer=lambda name: None)):
            self.assertFalse(self.app.SingleInstance.claim(instance, background=True))  # it's busy, but there: two at once would share their files
            self.assertEqual(listened, [])
            self.assertTrue(self.app.SingleInstance.claim(instance, background=True, wait_silent=True))  # uninstalling waits for it
        self.assertEqual((listened, instance._running), (["dawqol-test"], "holds running"))
        self.assertGreaterEqual(clock[0], 30)

    def test_a_mac_lets_the_lock_go_after_the_socket(self):
        """Qt deletes the socket by its name, and that could already be the next loader's if that had begun."""
        order = []
        instance = SimpleNamespace(_server=SimpleNamespace(close=lambda: order.append("socket")), _running=SimpleNamespace(close=lambda: order.append("lock")))
        self.app.SingleInstance.release(instance)
        self.assertEqual((order, instance._running), (["socket", "lock"], None))

    def test_uninstalling_removes_nothing_while_the_running_loader_stays(self):
        for claimed, code in ((False, 1), (True, 0)):  # the running loader didn't close in time, or it did
            instance = SimpleNamespace(claim=lambda background, wait_silent, anyway, claimed=claimed: claimed and wait_silent and anyway)  # also for a silent one
            with patch.object(self.app, "QCoreApplication", SimpleNamespace(instance=lambda: "the test's own")), \
                    patch.object(self.app, "SingleInstance", lambda: instance), patch.object(self.app.install, "uninstall") as uninstall, \
                    patch.object(self.app, "warn") as warned:
                self.assertEqual(self.app.run_uninstall(), code)
                self.assertEqual(uninstall.mock_calls, [call(False)] * claimed)
                self.assertEqual(warned.called, not claimed)  # the person hears why nothing was removed
                warned.reset_mock()
                self.assertEqual(self.app.run_uninstall(quiet=True), code)
                self.assertEqual(uninstall.mock_calls[1:], [call(True)] * claimed)
                self.assertFalse(warned.called)

    def test_uninstalling_quietly_is_asked_for_on_the_command_line(self):
        from dawqol.__main__ import main

        for flags, quiet in (([], False), (["--quiet"], True)):
            with patch.object(sys, "argv", ["dawqol", "--uninstall", *flags]), patch.object(self.app, "run_uninstall", return_value=0) as run, self.assertRaises(SystemExit) as ended:
                main()
            run.assert_called_once_with(quiet)
            self.assertEqual(ended.exception.code, 0)

    def test_uninstalling_waits_for_a_loader_that_doesnt_answer_and_a_start_leaves_it_alone(self):
        clock, listened, gone = [0.0], [], self.app.QLocalSocket.LocalSocketError.ServerNotFoundError

        class Socket:  # the running loader's: its main thread is busy quitting, so nobody answers, until it's gone
            def connectToServer(self, name):
                pass

            def waitForConnected(self, ms):
                return clock[0] < 100

            def error(self):
                return gone

            def write(self, data):
                pass

            def waitForBytesWritten(self, ms):
                return True

            def bytesAvailable(self):
                return 0

            def waitForReadyRead(self, ms):
                clock[0] += ms / 1000
                return False

            def disconnectFromServer(self):
                pass

            def abort(self):
                pass

        instance = SimpleNamespace(_name="dawqol-test", _version="9999", _server=SimpleNamespace(listen=lambda name: listened.append(name) or True))
        instance._wait_until_gone = lambda: self.app.SingleInstance._wait_until_gone(instance)
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with patch.object(self.app, "QLocalSocket", Socket), patch.object(self.app, "time", fake_time), \
                patch.object(self.app, "QLocalServer", SimpleNamespace(removeServer=lambda name: None)):
            # It may also be starting, or uninstalling: a second loader mustn't run beside it, or come after it
            self.assertFalse(self.app.SingleInstance.claim(instance, background=True))
            self.assertEqual((listened, clock[0]), ([], 2))
            self.assertTrue(self.app.SingleInstance.claim(instance, background=True, wait_silent=True))  # uninstalling
        self.assertEqual(listened, ["dawqol-test"])
        self.assertGreaterEqual(clock[0], 100)

    def test_a_loader_whose_pipe_is_busy_isnt_taken_for_gone(self):
        clock, listened, errors_ = [0.0], [], self.app.QLocalSocket.LocalSocketError

        class Socket:  # the running loader's main thread is busy, and Windows' pipe takes no connection until it's back
            def connectToServer(self, name):
                pass

            def waitForConnected(self, ms):
                return False

            def error(self):
                return errors_.UnknownSocketError if clock[0] < 100 else errors_.ServerNotFoundError

        instance = SimpleNamespace(_name="dawqol-test", _version="9999", _server=SimpleNamespace(listen=lambda name: listened.append(name) or True))
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        with patch.object(self.app, "QLocalSocket", Socket), patch.object(self.app, "time", fake_time), \
                patch.object(self.app, "sys", SimpleNamespace(platform="win32")), \
                patch.object(self.app, "QLocalServer", SimpleNamespace(removeServer=lambda name: None)):
            self.assertFalse(self.app.SingleInstance.claim(instance, background=True))  # a second one would run beside it
            self.assertEqual((listened, clock[0]), ([], 0))
            self.assertTrue(self.app.SingleInstance.claim(instance, background=True, wait_silent=True))  # uninstalling waits
        self.assertEqual(listened, ["dawqol-test"])
        self.assertGreaterEqual(clock[0], 100)

    def test_logging_out_ends_the_dawqol_login_only_once_telegram_has_left(self):
        self.app.Loader.log_out(self.loader)
        wait_for(lambda: len(self.events) > 1)
        time.sleep(0.1)
        self.assertEqual(self.events, ["no more songs", ("leave", "old-token", self.app.LEAVE_SECONDS)])  # the dawqol login still works meanwhile
        self.release.set()
        wait_for(lambda: ("link stopped", True) in self.events)
        self.assertEqual(self.events, ["no more songs", ("leave", "old-token", self.app.LEAVE_SECONDS), "left", ("link stopped", True)])

    def test_quitting_right_after_log_out_still_ends_the_dawqol_login(self):
        self.app.Loader.log_out(self.loader)
        wait_for(lambda: len(self.events) > 1)
        with patch.object(self.app, "QUIT_SECONDS", 0.2):
            self.app.Loader.stop(self.loader)  # Quit while Telegram is still leaving
        self.assertEqual(self.events, ["no more songs", ("leave", "old-token", self.app.LEAVE_SECONDS), ("link stopped", True), "telegram stopped"])
        self.release.set()
        wait_for(lambda: "left" in self.events)


class PiecesTest(unittest.TestCase):
    def test_long_words_split_between_lines(self):
        self.assertEqual(tg.pieces("Hi"), ["Hi"])
        text = "\n".join(f"line {number} " + "x" * 90 for number in range(100))
        parts = tg.pieces(text)
        self.assertGreater(len(parts), 2)
        self.assertTrue(all(len(part) <= tg.TEXT_LIMIT for part in parts))
        self.assertEqual("\n".join(parts), text)
        self.assertEqual([len(part) for part in tg.pieces("x" * 9000)], [4096, 4096, 808])
        self.assertEqual(tg.pieces(""), ["…"])

    def test_waits_in_words(self):
        self.assertEqual([tg.wait_words(seconds) for seconds in (5, 60, 89, 1500, 5340, 5400, 7500, 86400)],
                         ["a minute", "a minute", "a minute", "25 minutes", "89 minutes", "2 hours", "2 hours", "24 hours"])

    def test_telegrams_own_names_for_errors(self):
        self.assertEqual(tg.says(errors.FileReferenceExpiredError(None)), "FILE_REFERENCE_EXPIRED")
        self.assertEqual(tg.says(errors.rpc_message_to_error(RpcError(400, "FILE_REFERENCE_0_EXPIRED"), None)), "FILE_REFERENCE_0_EXPIRED")
        self.assertEqual(tg.says(errors.FloodWaitError(None, capture=5)), "FLOOD_WAIT")
        self.assertTrue(tg.file_reference(errors.rpc_message_to_error(RpcError(400, "FILE_REFERENCE_0_EXPIRED"), None)))
        self.assertFalse(tg.file_reference(errors.MediaEmptyError(None)))
        self.assertFalse(tg.file_reference(ValueError("FILE_REFERENCE_")))
        self.assertTrue(all(tg.unknown(error) for error in (errors.MessageIdInvalidError(None), errors.PeerIdInvalidError(None))))
        self.assertFalse(tg.unknown(errors.ChannelPrivateError(None)))


if __name__ == "__main__":
    unittest.main()
