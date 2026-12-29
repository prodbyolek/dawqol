"""The Downloader: a link to a song on YouTube, SoundCloud or Spotify becomes an MP3 in this computer's Downloads folder.

It all happens on this computer. dawqol.com only passes the link on and shows how far it is (see "downloads" in
api/live.py). Songs are done one after the other, each in these steps:

"queued"    others are first
"looking"   what is it? Spotify's own sound is locked (DRM), and it stays locked: a Spotify link only tells which song it
            is, by its public page, and the same recording is looked for on YouTube. SoundCloud only plays previews of
            most big artists' songs, and others not at all in some countries. These go the same way
"helpers"   the first time, the programs in helpers.json are fetched from GitHub and PyPI, the ones for Windows or for this
            Mac's chip: yt-dlp gets the sound, deno runs YouTube's own JavaScript for it, and ffmpeg makes the MP3. Before one
            is ever started, it has to have the checksum from helpers.json, which is a part of the signed loader
"loading"   the best sound they hand out comes down. Without a login that's up to about 160 kbps, as Opus or AAC
"making"    it becomes an MP3 with 320 kbps, so that next to nothing more gets lost, with title, artist and cover
"done" or "failed" (and why). Songs somebody stops are taken off the list.

What's done stays on the list, also after the loader was closed: it's noted in songs.json until somebody logs out or takes it off.
The File manager's part of the loader reaches those songs by their number, and only them (folders.py): that's how one goes on to
Stems, Metadata and the other tools.

Knows nothing about the website or the tray.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import logging
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import certifi

from .config import data_dir
from .folders import come_forward, inside, show as show_in_finder, write_json
from .login import trusting
from .system import MAC, drive_of, key

log = logging.getLogger(__name__)


def pinned() -> Dict[str, dict]:
    """The helper programs for this computer, from helpers.json: Windows' own, or a Mac's by its chip. A loader that runs as Intel's on
    one of Apple's chips gets Intel's, which run there too."""
    programs = json.loads(Path(__file__).with_name("helpers.json").read_text(encoding="utf-8"))
    macs = programs.pop("mac")
    return macs["arm64" if platform.machine() == "arm64" else "x86_64"] if MAC else programs


HELPERS = pinned()
KBPS = 320
MOST_SONGS = 30  # that are on their way at once
MOST_OVER = 60  # that stay on the list after that. All of them have to fit into one message to dawqol.com
MOST_TEXT = 2000
MOST_NAME = 240  # bytes in a song's name on a Mac. That leaves room for " (99).mp3.part"
LEFT = "left.json"  # in the helpers' folder: the songs that go on in a newer version of the loader
KEPT = "songs.json"  # beside that folder: the songs that are done
# Nobody out there needs to know that it's dawqol. Browsers say this on every Mac, whatever its chip and its macOS
BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)" if MAC else "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
# The helpers run without a window, and the DAW goes first: making MP3s takes all the power it can get
QUIETLY = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
NICELY = 10  # the same on a Mac, where programs start with 0 and the last ones in line have 20
NAMES = {"youtube": "YouTube", "soundcloud": "SoundCloud", "spotify": "Spotify"}
# Which of a site's sounds is the best one. yt-dlp's own idea of it is right, but for two things: it takes surround sound
# over stereo, and SoundCloud's 64 kbps over its 128. Where the sound only comes with a picture, the smallest picture does it.
BEST = {"youtube": "channels:2,+res", "soundcloud": "quality,abr"}
# That's how it is with YouTube's videos for adults. Their streams have the same sound as other videos, all but the two smallest.
# When there are no such streams, yt-dlp takes what's left
SOUND = "bestaudio/best[acodec=mp4a.40.2][protocol^=m3u8]/best"

A_BREAK = ("not a bot", "captcha challenge", "likely being blocked", "error 429", "rate-limit", "rate limit")  # in what yt-dlp says
OFFLINE = "Can’t get there. Check your internet, then try again."
CUT_OFF = ("nodename nor servname", "network is down", "no route to host", "host is down", "can't assign requested address")  # a Mac's words for that
FULL = "This computer’s disk is full. Make some room, then try again."
GONE = "There’s no song behind that link any more, or a part of the link is missing."
DISTRUST = "certificate_verify_failed"  # also there
BLOCKED = ("This Mac doesn’t let dawqol’s helper programs start. Allow them in System Settings › Privacy & Security, or in your virus scanner "
           "if you have one, then try again. On a company’s Mac, its rules may be the reason." if MAC else
           "This computer doesn’t let dawqol’s helper programs start, most likely because of its virus scanner. "
           "Allow them there, then try again.")
VIRUS, DAMAGED = (225, 226), (193, 216, 1392)  # Windows' numbers for a file it refuses, and for a program with the wrong things inside
# A Mac's, for a program that isn't allowed or isn't there, and for a damaged one or one for another chip: EBADEXEC, EBADARCH, EBADMACHO
REFUSED = (errno.EPERM, errno.EACCES, errno.ENOENT, errno.ENOEXEC, 85, 86, 88)
NO_DENO = "no supported javascript runtime could be found"  # in what yt-dlp says when deno didn't start
KEPT_OUT = "macOS doesn’t let dawqol into your Downloads folder. Allow it in System Settings › Privacy & Security › Files & Folders, then try again."


class Problem(Exception):
    """Says to the person why a song can't be had."""


class Refused(Problem):
    """Only this one video or track can't be had. The same song somewhere else still may."""


class Weak(Exception):
    """This video is there, but not with the sound it should have."""


class Found(Exception):
    """It can't get any better, so the rest of a search isn't needed."""


class Stopped(Exception):
    """They stopped it themselves, the loader is closing, or they have that song already."""


# ---------- Links ----------
# site/downloader/links.js reads them the same way, so that the page can say at once what's wrong with one.
# tests/links.json holds both to it.

ADDRESS = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?/[a-z0-9/?#%&=+~@!$.,:;_-]+", re.I | re.A)  # up to any other sign, also without a space
SPOTIFY_URI = re.compile(r"spotify:track:([A-Za-z0-9]{22})(?![A-Za-z0-9])")
VIDEO, TRACK, SLUG = re.compile(r"[A-Za-z0-9_-]{11}"), re.compile(r"[A-Za-z0-9]{22}"), re.compile(r"[A-Za-z0-9_-]{1,200}")
SHORT = {"on.soundcloud.com": "soundcloud", "spotify.link": "spotify", "spotify.app.link": "spotify", "spoti.fi": "spotify"}
NOT_ARTISTS = {"discover", "search", "you", "stream", "charts", "upload", "settings", "pages", "tags", "people"}
NOT_VIDEOS = {"videoseries", "live_stream"}  # in addresses of lists and channels, and as long as a video's id
NOT_SONGS = {"sets", "tracks", "albums", "reposts", "likes", "popular-tracks", "spotlight", "followers", "following", "comments"}
WRONG_LINKS = {
    "none": "That isn’t a link to a song.",
    "other": "That link isn’t from YouTube, SoundCloud or Spotify.",
    "list": "That link doesn’t go to one song. Open the song, then copy the link from there.",
}


class WrongLink(Problem):
    def __init__(self, kind: str):
        super().__init__(WRONG_LINKS[kind])
        self.kind = kind


def read_link(text: str) -> Tuple[str, str]:
    """Where the first link in a text goes, and the plain address of that one song. Nothing else is ever opened."""
    text = text[:MOST_TEXT]
    uri = SPOTIFY_URI.search(text)
    if uri:
        return "spotify", f"https://open.spotify.com/track/{uri[1]}"
    found = ADDRESS.search(text)
    if not found:
        raise WrongLink("none")
    link = found[0].rstrip(".,;:!?")  # what came after it in a sentence
    address = urllib.parse.urlsplit(link if re.match("https?://", link, re.I) else f"https://{link}")
    host = re.sub(r"^(www|m|music)\.", "", address.netloc.lower())
    parts = [part for part in address.path.split("/") if part]
    if host in SHORT:
        if len(parts) == 1 and SLUG.fullmatch(parts[0]):
            return SHORT[host], f"https://{host}/{parts[0]}"
    elif host in ("youtube.com", "youtube-nocookie.com", "youtu.be"):
        if host == "youtu.be":
            video = parts[0] if parts else ""
        elif parts and parts[0] in ("shorts", "live", "embed", "v"):
            video = parts[1] if len(parts) > 1 else ""
        else:
            video = urllib.parse.parse_qs(address.query).get("v", [""])[0] if parts == ["watch"] else ""
        video = re.split("[?&]", video)[0]  # "youtu.be/aqz-KE-bpKQ&t=42s", put together by hand
        if VIDEO.fullmatch(video) and video not in NOT_VIDEOS:
            return "youtube", f"https://www.youtube.com/watch?v={video}"
    elif host == "soundcloud.com":
        secret = len(parts) == 3 and parts[2].startswith("s-")  # a private song's link
        if ((len(parts) == 2 or secret) and parts[0] not in NOT_ARTISTS and parts[1] not in NOT_SONGS
                and all(SLUG.fullmatch(part) for part in parts)):
            return "soundcloud", "https://soundcloud.com/" + "/".join(parts)
    elif host == "open.spotify.com":
        if parts and (parts[0].startswith("intl-") or parts[0] == "embed"):
            parts = parts[1:]
        if len(parts) == 2 and parts[0] == "track" and TRACK.fullmatch(parts[1]):
            return "spotify", f"https://open.spotify.com/track/{parts[1]}"
    else:
        raise WrongLink("other")
    raise WrongLink("list")


# ---------- The web ----------

def _tls() -> ssl.SSLContext:
    """Like login.tls(), also while the loader is tried out against a site without TLS."""
    return trusting()


def _open(url: str, timeout: int = 20):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": BROWSER}), timeout=timeout, context=_tls())


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _ahead(url: str) -> str:
    """Where an address leads on to, or nothing."""
    opener = urllib.request.build_opener(_Stay, urllib.request.HTTPSHandler(context=_tls()))
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": BROWSER}), timeout=20) as page:
            # Spotify's end on a page that opens the app, or this address where there's none
            there = re.search(r"https://open\.spotify\.com/[\w/?=&%-]+", page.read(500_000).decode("utf-8", "replace"))
            return there[0] if there else ""
    except urllib.error.HTTPError as answer:
        there = answer.headers.get("Location") if answer.code in (301, 302, 303, 307, 308) else None
        return urllib.parse.urljoin(url, there) if there else ""


def open_short(url: str) -> Tuple[str, str]:
    """The song behind a link from an app's Share button. Only ever follows it to one of the three sites."""
    for _ in range(5):
        try:
            kind, url = read_link(_ahead(url))
        except WrongLink as wrong:
            if wrong.kind == "list":
                raise
            break
        if urllib.parse.urlsplit(url).netloc not in SHORT:
            return kind, url
    raise Problem("That short link didn’t lead to a song. Open it in your browser and copy the address from there.")


def spotify_song(url: str) -> dict:
    """What Spotify's public player page says about a song: title, artists, length and cover."""
    try:
        with _open(url.replace("/track/", "/embed/track/")) as reply:
            return read_spotify(reply.read(2_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as answer:
        if answer.code != 404:
            raise
        raise Problem(UNKNOWN) from None


UNKNOWN = "Spotify doesn’t know that song. Check the link."


def read_spotify(text: str) -> dict:
    found = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
    try:
        page = json.loads(found[1])["props"]["pageProps"]
        if page.get("status") == 404:
            raise Problem(UNKNOWN)
        song = page["state"]["data"]["entity"]
        title, artists = clean(song["title"]), [clean(artist["name"]) for artist in song["artists"]]
        seconds = song["duration"] / 1000
        if not title or not any(artists):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Problem("Spotify’s page for that song doesn’t say what it is. Paste a YouTube link to it instead.") from None
    try:
        cover = max(song["visualIdentity"]["image"], key=lambda image: image.get("maxWidth") or 0)["url"]
    except (AttributeError, KeyError, TypeError, ValueError):
        cover = ""
    return {"title": title, "artists": list(filter(None, artists)), "seconds": seconds, "cover": picture(cover)}


def soundcloud_song(url: str) -> Optional[dict]:
    """The same from SoundCloud's page, for a song that it doesn't hand out: it only plays a preview, locks the sound, or doesn't
    offer it in this country. Nothing for all others: yt-dlp gets those, or says why not."""
    try:
        with _open(url) as reply:
            return read_soundcloud(reply.read(3_000_000).decode("utf-8", "replace"))
    except (OSError, http.client.HTTPException):
        return None


def read_soundcloud(text: str) -> Optional[dict]:
    found = re.search(r"window\.__sc_hydration\s*=\s*(\[.*?\]);\s*</script>", text, re.S)
    try:
        song = next(part["data"] for part in json.loads(found[1]) if part["hydratable"] == "sound")
        sounds = song["media"]["transcodings"]
        if any(not sound["snipped"] and "encrypted" not in sound["format"]["protocol"] for sound in sounds) or not sounds and song["policy"] != "BLOCK":
            return None
        artist = clean((song.get("publisher_metadata") or {}).get("artist")) or clean(song["user"]["username"])
        title, seconds = without_artist(clean(song["title"]), artist), song["full_duration"] / 1000  # "duration" is the preview's
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration):
        return None
    if not title or not artist:
        return None
    return {"title": title, "artists": artist.split(", "), "seconds": seconds,  # "Tyler, The Creator" becomes two, which whose() knows
            "cover": picture(str(song.get("artwork_url") or "").replace("-large.", "-t500x500."))}


def without_artist(title: str, artist: str) -> str:
    """Of "Artist - Title", only the title. But with "Maya - 2011 Remaster", Maya sings a song of that name."""
    front, *rest = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if rest and words(front) and set(words(front)) <= set(words(artist)) | SMALL and (telling(rest[0]) or not PRESSINGS & set(words(rest[0]))):
        return rest[0]
    return title


def picture(url) -> str:
    """A cover's address, if it's really on one of the two sites. Without one, YouTube's picture does it too."""
    with suppress(ValueError):
        address = urllib.parse.urlsplit(str(url or ""))
        if address.scheme == "https" and (address.hostname or "").endswith((".spotifycdn.com", ".scdn.co", ".sndcdn.com")):
            return address.geturl()
    return ""


# ---------- Words ----------

def clean(text) -> str:
    """One line, without the signs nobody can see: some turn the text around them, others can't be in a file's name."""
    line = re.sub(r"\s+", " ", str(text or ""))
    return "".join(c for c in line if unicodedata.category(c) not in ("Cc", "Cf", "Cs")).strip()[:300]


LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ı": "i"})  # others are taken apart: "ö" is "o" with dots
SPACELESS = "\u0e00-\u0e7f\u1100-\u11ff\u3005-\u30ff\u3400-\u9fff\U00020000-\U0003ffff"  # Thai, Korean, Japanese and Chinese
VOWELS = "\u0900-\u109f\u1780-\u17ff"  # from Hindi to Khmer, many are signs at a letter. Python doesn't count these as parts of a word
WORD = re.compile(rf"(?:(?![{SPACELESS}_])[\w{VOWELS}])+|(?:(?=[{SPACELESS}])[\w{VOWELS}])+")  # "LIVE映像" is two
VERSION = {"ver", "versao", "versio", "versione", "versiyon", "versie", "verze", "wersja", "версия"}


def plain(text: str) -> str:
    text = "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if not unicodedata.combining(c) and unicodedata.category(c) != "Cf")
    return re.sub(r"['’`]", "", text.translate(LETTERS))


def words(text: str) -> List[str]:
    return ["version" if word in VERSION else word for word in WORD.findall(plain(text))]


def tight(text: str) -> str:
    return re.sub(r"\s", "", plain(text))


def one_name(text: str) -> str:
    """For comparing names, however they're written: "Simon & Garfunkel" and "Simon and Garfunkel" are the same."""
    return "".join(word for word in words(text) if word != "and") or tight(text)


def within(part: str, text: str) -> bool:
    """Whether a text has all the words of another. Without any words ("???"), or without spaces between them, like in
    Japanese, it has to be in there as it is."""
    asked = set(words(part))
    if asked and asked <= set(words(text)):
        return True
    return not (asked and part.isascii()) and tight(part) in tight(text)


def named(artist: str, text: str) -> bool:
    """Whether a text names somebody, in one piece. Only "The" in front of a longer name may be missing."""
    asked, there = ([word for word in words(line) if word != "and"] for line in (artist, text))
    if not asked or not artist.isascii():
        return within(artist, text)
    if asked[0] == "the" and len(asked) > 2:
        asked = asked[1:]
    return f" {' '.join(asked)} " in f" {' '.join(there)} "


# ---------- The same song on YouTube ----------

# Another recording, unless both titles say so ...
OTHER_RECORDINGS = set(map(plain, (
    "live", "vivo", "directo", "żywo", "concert", "concierto", "konzert", "koncert", "концерт", "cover", "covered", "karaoke", "караоке", "カラオケ", "노래방", "كاريوكي", "кавер", "remix", "rework", "refix", "flip", "vip",
    "acoustic", "acústico", "acústica", "acoustique", "akustik", "unplugged", "stripped", "session", "sessions", "rehearsal", "demo", "instrumental", "inst",
    "acapella", "acappella", "cappella", "capella", "piano", "pianoforte", "orchestral", "mashup", "bootleg", "lofi", "nightcore", "daycore", "sped", "slowed", "reverb",
    "parody", "reaction", "tutorial", "lesson", "reprise",
)))
# ... and these aren't quite the song either. Only the video's title matters there: when Spotify says "Radio Edit", a video
# with the same length is that one, also when it doesn't say so.
NOT_QUITE = {"version", "mix", "radio", "clean", "censored", "3d", "8d", "16d", "432hz", "boosted", "muffled", "pitched", "remake", "recorded", "rerecorded",
             "tribute", "style", "famous", "originally", "performed", "drumless", "bassless", "backing", "vocal", "vocals", "removed", "минус", "isolated",
             "stems", "without", "edit", "boost", "playthrough", "chords", "tab", "tabs", "alternate", "take", "outtake", "stage", "fancam", "festival", "tour",
             "audition", "auditions", "explains", "explained", "meaning", "reacts"}
# The same in more than one word, and in languages that write without spaces: covers, concerts, karaoke, arrangements, fans' recordings
NOT_QUITE_EITHER = tuple(map(plain, ("type beat", "the voice", "x factor", "got talent", "tiny desk", "colors show", "カラオケ", "歌ってみた", "弾いてみた", "叩いてみた", "弾き語り", "ライブ",
                    "コンサート", "ピアノ", "アコースティック", "リミックス", "노래방", "커버", "콘서트", "라이브", "피아노", "어쿠스틱", "리믹스", "직캠", "무대", "翻唱", "伴奏", "演唱会", "演唱會",
                    "现场", "現場", "钢琴", "鋼琴", "吉他")))
AS_IT_IS = re.compile(r"\b(?:original|album|single|full|official|explicit|studio) (?:mix|edit|ver(?:sion)?)\b", re.I)  # no other version
# Says which pressing of the song it is. Videos often leave that out.
PRESSINGS = {"remaster", "remastered", "version", "edit", "single", "album", "original", "extended", "radio", "mono", "stereo",
             "bonus", "deluxe", "anniversary", "soundtrack", "from", "live", "explicit"}
# Words in a video's title that don't say which recording it is. Any other may, like the place of a concert
HARMLESS = PRESSINGS | set(map(plain, (
    "official", "oficial", "officiel", "ufficiale", "offizielles", "video", "videoclip", "videoklip", "musikvideo", "clip", "klip", "music", "audio", "song", "mv", "m", "v",
    "visualizer", "visualiser", "lyrics", "lyric", "lyrical", "letra", "letras", "legendado", "paroles", "testo", "tekst", "text", "songtext", "歌詞", "subtitles", "full",
    "hd", "hq", "uhd", "4k", "1080p", "720p",
)))
FILMED = {"video", "videoclip", "videoklip", "musikvideo", "clip", "klip", "mv", "visualizer", "visualiser"}
SMALL = {"the", "a", "an", "and", "at", "in", "on", "of", "for", "by", "to", "feat", "ft", "featuring", "with"}
GUESTS = re.compile(r"\b(?:feat|ft|featuring|with|duet)\b\.?([^()\[\]|]*)", re.I)
COMPOSERS = set("albeniz albinoni bach bartok beethoven bellini berlioz bizet boccherini borodin brahms britten bruch bruckner buxtehude chopin copland "
                "corelli couperin debussy delibes donizetti dukas dvorak elgar faure gluck gounod granados grieg handel haydn holst janacek khachaturian liszt "
                "mahler mascagni massenet mendelssohn monteverdi mozart mussorgsky offenbach orff pachelbel paganini pergolesi poulenc prokofiev puccini purcell "
                "rachmaninoff rachmaninov rameau ravel respighi rimsky rossini saens satie scarlatti schubert schumann scriabin shostakovich sibelius smetana "
                "strauss stravinsky tchaikovsky telemann verdi vivaldi wagner".split())
WORK = re.compile(r"(?<!['’])\b(?:[Oo]p|BWV|KV?|RV|HWV|Hob|WoO|D|L|S|M|P|Z)\.? ?(?:[IVX]+[a-z]?:)?\d")  # classical titles have such numbers
SECONDS_APART = 4  # the same recording has the same length, give or take some silence ...
SECONDS_SURE = 1.5  # ... and when a label puts the same file on both sites, only the rounding differs


def telling(text: str) -> List[str]:
    """The words that say which version it is, or whose: of "Live in Berlin, 2024", that's "berlin"."""
    return [word for word in words(text) if word not in PRESSINGS | SMALL and not word[0].isdigit()]


def name_parts(title: str) -> List[str]:
    """What a video's title has to say too: of "Song (feat. Somebody) - 2011 Remaster", that's "Song", and of "Song (Maya's
    Version)" it's both "Song" and "mayas"."""
    wanted = []
    for part in filter(str.strip, re.split(r"\s[-–—]\s|[()\[\]]", unicodedata.normalize("NFKC", title))):
        part, said = re.sub(r"(?:^|\s)(?:feat|ft|featuring)\b.*", "", part, flags=re.I).strip(), set(words(part))
        if wanted and re.match(r"with\b", part, re.I):
            continue
        if wanted and PRESSINGS & said:
            part = " ".join(telling(part)) if "live" in said or "version" in said and "from" not in said else ""
        if part:
            wanted.append(part)
    return wanted or [title]


def credits(video: dict) -> str:
    return " ".join(map(str, (video.get("title") or "", video.get("channel") or video.get("uploader") or "", *(video.get("artists") or []))))


def players(song: dict) -> List[str]:
    """Who plays a piece of classical music. The first of its artists is who wrote it."""
    first, *others = song["artists"]
    return others if WORK.search(song["title"]) or COMPOSERS & set(words(first)) else []


def whose(song: dict, video: dict) -> int:
    """2: the label put it there, so it's the recording itself. YouTube makes these videos, and only they have an album.
    1: it's on the artist's channel. 0: somebody else's."""
    channel, track = str(video.get("channel") or video.get("uploader") or ""), str(video.get("track") or "")
    artists = set(map(one_name, (*song["artists"], ", ".join(song["artists"]))))
    if channel.endswith(" - Topic") and one_name(channel[:-8]) in artists:  # and not "Maya Tribute Band"
        return 2
    if (track and video.get("album") and artists & set(map(one_name, video.get("artists") or []))
            and tight(track) == tight(str(video.get("title") or ""))):  # or YouTube only says which song is in a fan's video
        return 2
    owner = one_name(channel.split(" and ")[0])  # "Maya and 2 more", when a video belongs to several. With a TV show, that one's first
    return int(bool(artists & {one_name(channel), owner, re.sub(r"(vevo|official|music|tv|band)$", "", owner)}))


def doubts(song: dict, video: dict) -> int:
    """What speaks against a video, but doesn't rule it out, because titles leave so much out and add so much: 2 each when it
    doesn't name a guest or a version that the song does, and when it names a guest the song doesn't have. 1 for other words."""
    title, known = str(video.get("title") or ""), set(words(" ".join((song["title"], *song["artists"]))))
    guests = [set(words(guest)) - SMALL - HARMLESS for guest in GUESTS.findall(title)]
    more = [word for word in words(title) if word not in known | SMALL | HARMLESS and not re.fullmatch(r"(19|20)\d\d", word)]
    return 2 * bool(set(telling(song["title"])) - set(words(credits(video)))) + 2 * any(guest and not guest & known for guest in guests) + bool(more)


def settled(song: dict, video: dict, uploader: int) -> bool:
    """Whether one of the same_songs() is so good that there's no need to look any further: from the artist (1) or the label
    (2, see whose()), just as long, and not the song's film. That one can have other sounds in it."""
    film = FILMED & (set(words(str(video.get("title") or "").replace("M/V", "MV"))) - set(words(song["title"])))
    return whose(song, video) >= uploader and not film and not doubts(song, video) and abs(video["duration"] - song["seconds"]) <= SECONDS_SURE


def same_songs(song: dict, found: List[dict]) -> List[dict]:
    """The videos with this recording, the best one first. Rather none than another song."""
    said, known = Counter(words(song["title"])), Counter(words(" ".join((song["title"], *song["artists"]))))
    performers, name = players(song), " ".join(words(song["title"]))
    film = set(telling(re.split(r"\bfrom\b", song["title"], flags=re.I)[-1])) if said["from"] else set()
    fitting = []
    for place, video in enumerate(found):
        title, seconds = str(video.get("title") or ""), video.get("duration")
        if not VIDEO.fullmatch(str(video.get("id"))) or not isinstance(seconds, (int, float)):
            continue
        heard = Counter(words(AS_IT_IS.sub("", title)))
        apart, uploader = abs(seconds - song["seconds"]), whose(song, video)
        # A label says who it is. Its covers have the artist in their title too ("Made Famous by ...")
        by = " ".join(map(str, video["artists"])) if video.get("album") and video.get("artists") else credits(video)
        if (apart > SECONDS_APART
                or not all(within(part, title) for part in name_parts(song["title"]))
                or not (uploader == 1 and not performers or any(named(artist, by) for artist in performers or song["artists"]))
                or any(heard[word] > known[word] or said[word] > heard[word] for word in OTHER_RECORDINGS)
                or any(heard[word] and not known[word] for word in NOT_QUITE)
                or any(sign in " ".join(words(title)) and sign not in name for sign in NOT_QUITE_EITHER)
                or heard["from"] and film - set(heard)):  # songs of the same name from two films
            continue
        fitting.append(((-doubts(song, video), uploader, apart <= SECONDS_SURE, heard == said,  # labels put nothing else into the title
                         len(said.keys() & heard.keys()) - len(heard.keys() - known.keys()), -apart, -place), video))
    best = {}
    for _, video in sorted(fitting, key=lambda each: each[0], reverse=True):
        best.setdefault(video["id"], video)  # both searches can have it
    return list(best.values())


# ---------- Names and tags ----------

def describe(info: dict) -> Tuple[str, str, str]:
    """Title, artist and the file's name, from what YouTube or SoundCloud say about it."""
    title, track = clean(info.get("title")) or "Song", clean(info.get("track"))
    artists = list(filter(None, map(clean, info.get("artists") or [])))
    known = bool(track and artists and within(track, title))  # or it's only a song that plays in a video
    if known and info.get("album") and within(title, track):  # the label says so itself. "Song (slowed)" isn't its "Song"
        return track, ", ".join(artists), credited(track, artists)
    artist = ", ".join(artists) if known else re.sub(r"\s+-\s+Topic$", "", clean(info.get("uploader") or info.get("channel")))
    says_it = not artist or within(artist, title) or re.search(r"\s[-–—]\s", title)  # "Artist - Title" already
    return title, artist, title if says_it else f"{artist} - {title}"


def credited(title: str, artists: List[str]) -> str:
    return f"{', '.join(artists[:3])} - {title}"


def file_name(name: str) -> str:
    """The name, so that Windows takes it. It's the same on a Mac: songs go on to other people."""
    if MAC:  # where "é" is often two signs, and one everywhere else
        name = unicodedata.normalize("NFC", name)
    name = re.sub(r"(?<=\d):(?=\d)", ".", clean(name))  # "4:44"
    name = re.sub(r"(?<!\w)[?*]+(?!\w)", lambda signs: signs[0].replace("?", "？").replace("*", "＊"), name)  # songs called "???"
    swaps = {":": " -", "/": "-", "\\": "-", "|": "-", '"': "'", "<": "", ">": "", "?": "", "*": ""}
    name = re.sub(r"\s+", " ", name.translate(str.maketrans(swaps))).strip(" .")[:120].strip(" .")
    if MAC:  # it counts a name's bytes, and a Japanese letter has three
        name = name.encode()[:MOST_NAME].decode("utf-8", "ignore").strip(" .")
    if not name or re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name, re.I):
        name = f"Song {name}".strip()
    return name


def free_place(folder: Path, name: str) -> Path:
    place, number = folder / f"{name}.mp3", 2
    while place.exists():
        place, number = folder / f"{name} ({number}).mp3", number + 1
    return place


def put(made: Path, file: Path) -> None:
    """Moves a finished file. Onto another drive, or while a virus scanner reads it, it can only be copied. Then it gets its
    name once all of it is there."""
    try:
        made.rename(file)
    except OSError:
        part = file.with_name(f"{file.name}.part")
        try:
            shutil.copyfile(made, part)
            part.rename(file)
        except OSError:
            with suppress(OSError):
                part.unlink()
            raise


def first_free(folder: Path, name: str, end: str) -> Path:
    """Makes an empty file with the first name that nothing in there has. To look and then to rename isn't enough on a Mac: that
    replaces what got the name in between."""
    number = 1
    while True:
        place = folder / f"{name}{f' ({number})' if number > 1 else ''}{end}"
        try:
            open(place, "xb").close()
            return place
        except FileExistsError:
            number += 1


def put_copy(made: Path, folder: Path, name: str) -> Path:
    """put() for a Mac, where it's always a copy. Any app may make new files in the Downloads folder, and read those again later. But
    before one opens a file there that comes from elsewhere, or looks around, macOS asks the person."""
    part, file = first_free(folder, name, ".mp3.part"), None
    try:
        shutil.copyfile(made, part)
        file = first_free(folder, name, ".mp3")
        part.rename(file)  # which replaces that empty one
        return file
    except OSError:
        for ours in filter(None, (part, file)):
            with suppress(OSError):
                ours.unlink()
        raise


def real_folder(file: Path) -> str:
    try:
        return os.path.realpath(file.parent)
    except OSError:  # on a network drive that's gone
        return str(file.parent)


def deleted(file: Path) -> bool:
    """Whether a song is gone for sure. While its drive isn't there or doesn't answer, nobody knows."""
    try:
        return not file.is_file() and os.path.exists(drive_of(str(file)) + os.sep)
    except OSError:
        return False


def downloads_folder() -> Path:
    if MAC:
        return Path.home() / "Downloads"  # Finder shows it in the person's language, but that's its name in all of them
    from PySide6.QtCore import QStandardPaths

    return Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation) or Path.home() / "Downloads")


# ---------- The helpers' side ----------

def why_not(kind: str, said: str, searching: bool = False) -> Problem:
    """yt-dlp's errors in plain words. Its warnings are mostly advice. But when it isn't let through, or the connection breaks,
    often only they say so, and its error is that there's nothing to load."""
    where = NAMES[kind]
    lines = [re.sub(r"^((?:error|warning): )\[[^\]]*\] .*?: ", r"\1", line) for line in said.lower().splitlines()]  # without the song's name
    a_break = (A_BREAK, f"{where} wants a break from this computer. Try again in an hour or so.")
    this_song = () if searching else (
        (("drm protected",), f"{where} locks that one, so it can’t be downloaded."),
        (("premieres in", "will begin in"), "That one isn’t out yet."),
        (("private video", "is private", "members-only", "join this channel", "premium members", "requires payment",
          "age-restricted", "inappropriate for some users", "registered users", "sign in"),
         f"{where} doesn’t play that one to everybody: it’s private, or only for members, for adults or after logging in. So dawqol can’t get it."),
        (("in your country", "geo restriction"), f"{where} doesn’t offer that one in your country."),
        (("administrator restrictions",), f"The network this computer is in doesn’t let {where} play that one."),
        (("video unavailable", "video is not available", "video is unavailable", "recording is not available", "error 404", "has been removed", "no longer available",
          "been terminated", "does not exist"), GONE),
    )
    this_computer = (
        (("no space left", "winerror 112]"), FULL),
        ((DISTRUST,), f"This computer can’t make a secure connection to {where}. Check its date and time, and whether a virus scanner or a company’s network gets in between."),
        (("getaddrinfo", "failed to resolve", "timed out", "connection refused", "connection reset", "connectionreset", "connection aborted", "connection broken",
          "more expected", "unexpected_eof", "unreachable", "winerror 100", *(CUT_OFF if MAC else ())), OFFLINE),
    )
    for text, reasons in ((" ".join(line for line in lines if line.startswith("error")), (a_break, *this_song, *this_computer)),
                          (" ".join(lines), (a_break, *this_computer))):
        for signs, why in reasons:
            if any(sign in text for sign in signs):
                return Refused(why) if (signs, why) in this_song else Problem(why)
    return Refused(f"{where} didn’t hand it out. Try again in a minute. If no link works any more, the loader needs an update from us.")


HAD = "You have that one already, so it wasn’t downloaded again."
WEAK = "YouTube only hands out a weak sound of that one. Another link to it may sound better."


def weak(info: dict) -> bool:
    """What's left when a video of YouTube has neither a sound of its own nor a good stream (see SOUND): a small old kind of
    video, whose sound often lacks the highs, and the two smallest streams."""
    return str(info.get("format_id")).split("-")[0] in ("18", "91", "92")


def trouble(error: Exception) -> str:
    """What went wrong on this computer or on the way, in plain words."""
    if getattr(error, "errno", None) == errno.ENOSPC:
        return FULL
    if getattr(error, "winerror", None) in VIRUS:
        return BLOCKED
    if isinstance(error, urllib.error.HTTPError):
        return "The other side isn’t answering properly right now. Try again in a few minutes."
    if (isinstance(error, (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, socket.timeout, ssl.SSLError))
            or isinstance(error, OSError) and 10050 <= (error.errno or 0) <= 10065  # Windows' numbers for a network that's gone
            or MAC and getattr(error, "errno", None) in (errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL)):
        return OFFLINE
    return "Something went wrong on this computer. Try again."


# Covers are square, like those of songs, which YouTube puts on a wide picture. Its small pictures (640 x 480 and less) are
# that wide picture too, with black bars above and below: these go first.
SQUARE = "crop=iw:'if(eq(3*iw,4*ih)*lte(iw,640),iw*9/16,ih)',crop='min(iw,ih)':'min(iw,ih)',scale='min(1000,iw)':-1"


def mp3_arguments(source: str, cover: str, tags: Dict[str, str], target: str) -> List[str]:
    """What ffmpeg has to do. It runs in the folder with these files."""
    arguments = ["-hide_banner", "-nostdin", "-y", "-i", source, *(["-i", cover] if cover else []), "-map", "0:a:0"]
    if cover:
        # Nothing here may limit the picture to one frame, like -frames:v does: ffmpeg would end the sound with it. And with
        # more than one thread, it only hands the picture over at the very end, and keeps the whole MP3 in memory until then
        arguments += ["-map", "1:v:0", "-c:v", "mjpeg", "-q:v", "3", "-threads:v", "1", "-disposition:v:0", "attached_pic", "-filter:v", SQUARE,
                      "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    arguments += ["-af", "aformat=sample_rates=44100|48000"]  # whichever is closer. Only MP3s with these can have 320 kbps
    arguments += ["-c:a", "libmp3lame", "-b:a", f"{KBPS}k", "-map_metadata", "-1", "-id3v2_version", "3"]  # Windows reads version 3
    for name, value in tags.items():
        if value:
            arguments += ["-metadata", f"{name}={value}"]
    return arguments + ["-progress", "pipe:1", "-nostats", target]


def mp3_seconds(file: Path) -> float:
    """How long one of our MP3s is. Each second takes up the same, so its size says it."""
    with open(file, "rb") as mp3:
        head = mp3.read(10)
    tags = 10 + sum(part << shift for part, shift in zip(head[6:], (21, 14, 7, 0))) if head[:3] == b"ID3" else 0
    return (file.stat().st_size - tags) / (KBPS * 125)


# ---------- The list ----------

@dataclass
class Song:
    id: int
    kind: str
    url: str
    title: str = ""
    artist: str = ""
    step: str = "queued"
    done: int = -1  # percent of this step, or -1 when nobody knows
    why: str = ""
    file: Optional[Path] = None
    size: int = 0  # of the file
    when: int = 0  # it was done, in seconds
    found: bool = False  # another site's song, whose recording was looked for on YouTube
    had: bool = False  # a short link led here again, which only turned out on the way
    before: List[int] = field(default_factory=list)  # the ids it had until then
    stopped: threading.Event = field(default_factory=threading.Event)
    process: Optional[subprocess.Popen] = None

    @property
    def over(self) -> bool:
        return self.step in ("done", "failed")


class Downloads:
    """command(), clear() and songs may be used from any thread. on_change is called whenever songs has something new."""

    def __init__(self, folder: Optional[Path] = None, home: Optional[Path] = None, helpers: Optional[Dict[str, dict]] = None):
        self.on_change: Callable[[], None] = lambda: None
        self.handing_over = False  # a newer version is about to take over, and goes on with the list
        self._folder = folder
        self._home = home or data_dir() / "helpers"
        self._notes = self._home.with_name(KEPT)
        self._wanted = HELPERS if helpers is None else helpers
        self._songs: List[Song] = []  # newest first
        self._got: List[int] = []  # which links arrived lately, by the numbers that the page gave them
        self._lock = threading.RLock()
        self._work = threading.Condition(self._lock)
        self._closing = False
        self._windows_trusts = False
        self._renewed: List[Path] = []  # helpers that didn't start, and that were fetched again for it
        self._last = int(time.time() * 1000)  # so that an id from before a restart never means another song
        self._remember()
        self._thread = threading.Thread(target=self._run, name="downloads", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._work:
            self._closing = True
            left = [song.url for song in reversed(self._songs) if song.step != "done" and not song.stopped.is_set()]
            for song in self._songs:
                self._halt(song)
            self._work.notify()
        if self.handing_over and left:  # also what failed: when YouTube has changed something, only a newer version can get it
            try:
                self._home.mkdir(parents=True, exist_ok=True)
                (self._home / LEFT).write_text(json.dumps(left), encoding="utf-8")
            except OSError:
                log.exception("Downloader: could not hand over the list")
        if self._thread.is_alive():
            self._thread.join(timeout=4)

    def clear(self) -> None:
        """Somebody logged out: their songs are none of the next one's business."""
        with self._lock:
            for song in self._songs:
                self._halt(song)
            self._songs = []
            self._note_down()
        self.on_change()

    @property
    def songs(self) -> List[dict]:
        with self._lock:
            return [{"id": song.id, "from": song.kind, "link": song.url[:200], "title": song.title[:120], "artist": song.artist[:120],
                     "step": song.step, "done": song.done, "why": f"{HAD} {song.why}".strip() if song.had else song.why,
                     **({"name": song.file.name, "size": song.size, "when": song.when, "found": song.found} if song.file else {})} for song in self._songs]

    def file_of(self, number: int) -> Optional[Path]:
        """Where a song that's done is, for the File manager's part."""
        with self._lock:
            return next((song.file for song in self._songs if number in (song.id, *song.before)), None)

    def made(self, path: str) -> bool:
        """Whether a file is one of the songs on its list. For Audio Monitor's Export check, through the File manager's part: they're nobody's renders."""
        with self._lock:
            return any(song.file and os.path.normcase(str(song.file)) == os.path.normcase(path) for song in self._songs)

    def moved(self, old: str, new: str) -> None:
        """The File manager's part moved, renamed or changed something. A song on the list goes along."""
        with self._lock:
            there = False
            for song in self._songs:
                here = song.file and os.path.join(real_folder(song.file), song.file.name)
                if here and inside(key(here), key(old)):
                    # On a Mac the two can be written differently (see key), so there the folders are only counted
                    song.file, there = (Path(new, *Path(here).parts[len(Path(old).parts):]) if MAC else
                                        Path(os.path.normpath(os.path.join(new, os.path.relpath(here, old))))), True
                    with suppress(OSError):
                        song.size = song.file.stat().st_size
            if there:
                self._note_down()
        if there:
            self.on_change()

    def _note_down(self) -> None:
        """Keeps what's done for the next start."""
        try:
            write_json(self._notes, [{"id": song.id, "from": song.kind, "url": song.url, "title": song.title, "artist": song.artist, "why": song.why, "file": str(song.file),
                                      "size": song.size, "when": song.when, "found": song.found} for song in self._songs if song.file])
        except OSError:
            log.exception("Downloader: could not note down the list")

    def _remember(self) -> None:
        try:
            for each in json.loads(self._notes.read_text(encoding="utf-8"))[:MOST_OVER]:
                file = Path(each["file"])
                if not deleted(file):  # one in the bin is of no use here
                    self._songs.append(Song(int(each["id"]), str(each["from"]), str(each["url"]), str(each["title"]), str(each["artist"]), "done", 100, str(each["why"]),
                                            file, int(each["size"]), int(each["when"]), each["found"] is True))
        except (OSError, ValueError, TypeError, KeyError):
            pass  # mostly because there's nothing yet

    @property
    def got(self) -> List[int]:
        with self._lock:
            return self._got

    def command(self, message: dict) -> None:
        """What somebody does on the page: "get" a link, or "stop", "again" or "show" a song on the list."""
        with self._lock:
            do, song = message.get("do"), next((song for song in self._songs if song.id == message.get("id")), None)
            if do == "get" and isinstance(message.get("link"), str):
                self._add(message["link"])
                if type(message.get("ask")) is int:
                    self._got = [*self._got, message["ask"]][-2 * MOST_SONGS:]
            elif do == "stop" and song:
                self._halt(song)
                self._drop(song)  # at once, also when a site that doesn't answer still has to time out
            elif do == "again" and song and song.step == "failed":
                self._drop(song)
                self._add(song.url)
            elif do == "show" and song and song.file:
                show(song.file)
            if song and song.file and song not in self._songs:
                self._note_down()
        self.on_change()

    def _add(self, link: str) -> None:
        self._last += 1
        try:
            song = Song(self._last, *read_link(link))
        except WrongLink as wrong:  # the page says so before it sends anything
            song = Song(self._last, "", link[:200], step="failed", why=str(wrong))
        same = self._same(song.url)
        if same:
            if same.over:  # the page says that they have it
                self._to_the_top(same)
            return
        if sum(not old.over for old in self._songs) >= MOST_SONGS:
            song.step, song.why = "failed", "That’s a lot at once. Wait until some of them are done."
        self._songs.insert(0, song)
        self._make_room()
        self._work.notify()

    def _same(self, url: str) -> Optional[Song]:
        """The song that an address leads to, if it's on the list: one that's coming, or one that's done and still there."""
        songs = [song for song in self._songs if song.url == url]
        same = next((song for song in songs if not song.over), None) or next((song for song in songs if song.file and os.path.isfile(song.file)), None)
        if not same:
            for song in songs:
                song.had = False  # it gets downloaded again now
        return same

    def _to_the_top(self, song: Song) -> None:
        self._songs = [song, *(other for other in self._songs if other is not song)]

    def _drop(self, song: Song) -> None:
        self._songs = [other for other in self._songs if other is not song]

    def _make_room(self) -> None:
        """Takes the oldest songs off a list that's full: those that are done first, because one that failed may still be wanted."""
        over = sorted((song for song in reversed(self._songs) if song.over), key=lambda song: song.step == "failed")
        for song in over[:max(0, len(over) - MOST_OVER)]:
            self._drop(song)

    def _halt(self, song: Song) -> None:
        song.stopped.set()
        process = song.process
        if process:
            end(process)

    def _note(self, song: Song, step: str, done: float = -1) -> None:
        if song.stopped.is_set():
            raise Stopped
        done = max(-1, min(100, int(done)))
        if step == song.step:
            done = max(done, song.done)  # what's left is only guessed at times
        if (step, done) != (song.step, song.done):
            with self._lock:
                song.step, song.done = step, done
            self.on_change()

    # The work, on its own thread

    def _run(self) -> None:
        try:
            for link in json.loads((self._home / LEFT).read_text(encoding="utf-8")):
                self.command({"do": "get", "link": link})
        except (OSError, ValueError, TypeError):
            pass  # mostly because there's nothing left
        try:
            self._sweep()
        except OSError:
            log.exception("Downloader: could not clean up")
        while True:
            with self._work:
                while not self._closing and not any(song.step == "queued" for song in self._songs):
                    self._work.wait()
                if self._closing:
                    return
                song = [song for song in self._songs if song.step == "queued"][-1]  # the one that waits longest
                song.step = "looking"
            self.on_change()
            why = ""
            try:
                self._get(song)
            except Stopped:
                with self._lock:
                    self._drop(song)
            except Problem as problem:
                why = str(problem)
            except Exception as error:
                log.exception("Downloader: a song from %s didn't work", NAMES[song.kind])
                why = trouble(error)
            if why:
                with self._lock:
                    if song.stopped.is_set():  # it ended because of that
                        self._drop(song)
                    song.step, song.done, song.why = "failed", -1, why
                    self._make_room()
            self.on_change()

    def _get(self, song: Song) -> None:
        if urllib.parse.urlsplit(song.url).netloc in SHORT:
            kind, url = open_short(song.url)
            with self._lock:
                if song.stopped.is_set():
                    raise Stopped
                same = self._same(url)
                if same and same.over:
                    # The link's row becomes that song: by its old id, the page may be about to take it off the list (hide() in downloader.js)
                    self._drop(song)
                    same.before, same.id, same.had = [*same.before, same.id], song.id, True
                    self._to_the_top(same)
                    self._note_down()
                    raise Stopped
                if same:  # it still waits, and this one came first
                    self._drop(same)
                song.kind, song.url = kind, url
        wanted = spotify_song(song.url) if song.kind == "spotify" else soundcloud_song(song.url) if song.kind == "soundcloud" else None
        if wanted:
            song.title, song.artist, song.found = wanted["title"], ", ".join(wanted["artists"]), True
            self.on_change()
        programs = self._helpers(song)
        self._note(song, "looking")
        place = Path(tempfile.mkdtemp(prefix="song-", dir=self._home))
        try:
            urls, cover = [song.url], ""
            if wanted:
                urls, cover = self._match(song, programs, place, wanted), self._cover(wanted["cover"], place)
            info = self._load_first(song, programs, place, urls, with_cover=not cover)
            name = credited(song.title, wanted["artists"]) if wanted else describe(info)[2]
            cover = cover or next(iter(sorted(path.name for path in place.glob("cover.*"))), "")
            self._save(song, self._make(song, programs, place, info, cover), name, WEAK if weak(info) else "")
        finally:
            clear_away(place)

    def _match(self, song: Song, programs: Dict[str, Path], place: Path, wanted: dict) -> List[str]:
        """Addresses of the same recording on YouTube, the best one first."""
        names = wanted["artists"][:3 if players(wanted) or song.kind == "soundcloud" else 1]  # SoundCloud's may be parts of one name
        asked = re.sub(r'(?<!\w)-|["|]', " ", " ".join((*names, wanted["title"])))  # these mean something in a search
        found, said = self._search(song, programs, place, f"ytsearch15:{asked}", "--flat-playlist")
        best = same_songs(wanted, found)
        if not best or not settled(wanted, best[0], 1):
            # The label's own upload is often not among them. YouTube Music's search for songs has it, but that one takes longer: it
            # only says how long a song is once that's opened. That's about 3 seconds for the first one and 1 for each after it,
            # without YouTube's JavaScript, which only the sound needs. yt-dlp then finds no sound, and mustn't mind. So when it
            # isn't let through, that's only a warning too.
            songs, more = self._search(song, programs, place, f"https://music.youtube.com/search?q={urllib.parse.quote(asked)}#songs",
                                       "--playlist-items", "1:4", "--extractor-args", "youtube:player_skip=js", "--ignore-no-formats-error",
                                       enough=lambda video: bool(same_songs(wanted, [video])) and settled(wanted, video, 2))
            best, said = same_songs(wanted, found + songs), said + more
            if not best and (not songs and re.search(r"^ERROR", said, re.M) or any(sign in said.lower() for sign in A_BREAK)):  # so it may well be there
                log.warning("Downloader: searching failed: %s", said[-1500:])
                raise why_not("youtube", said, searching=True)
        if not best:
            raise Problem(f"{'Spotify locks its sound' if song.kind == 'spotify' else 'SoundCloud doesn’t hand that one out'}, so dawqol looked for that recording on YouTube "
                          "and didn’t find it. If you find it there, paste that link.")
        return [f"https://www.youtube.com/watch?v={video['id']}" for video in best]

    def _search(self, song: Song, programs: Dict[str, Path], place: Path, where: str, *options: str,
                enough: Callable[[dict], bool] = lambda video: False) -> Tuple[List[dict], str]:
        found: List[dict] = []

        def read(line: str) -> None:
            if line.startswith("FOUND "):
                found.append(json.loads(line[6:]))
                if enough(found[-1]):
                    raise Found

        said = ""
        with suppress(Found):
            said = self._yt_dlp(song, programs, place, [
                *options, "--print", "FOUND %(.{id,title,channel,uploader,duration,track,artists,album})j", "--", where,
            ], read)[1]
        return found, said

    def _cover(self, url: str, place: Path) -> str:
        if url:
            try:
                with _open(url) as reply:
                    (place / "cover.jpg").write_bytes(reply.read(8_000_000))
                return "cover.jpg"
            except (OSError, http.client.HTTPException):
                pass  # YouTube's picture does it too
        return ""

    def _yt_dlp(self, song: Song, programs: Dict[str, Path], place: Path, arguments: List[str], read: Callable[[str], None]) -> Tuple[int, str]:
        tried: List[str] = []
        while True:
            code, said = self._start(song, [
                str(programs["yt-dlp"]), "--ignore-config", "--no-plugin-dirs", "--color", "never", "--no-playlist", "--socket-timeout", "20",
                "--retry-sleep", "http,fragment:2", "--file-access-retries", "300",  # for short gaps, and virus scanners that hold on to what came
                "--cache-dir", str(self._home / "cache"), "--js-runtimes", f"deno:{programs['deno']}", "--ffmpeg-location", str(programs["ffmpeg"]),
                *(["--compat-options", "no-certifi"] if self._windows_trusts else []), *arguments,
            ], place, read)
            if not code:
                return code, said
            if NO_DENO in said.lower() and (MAC or programs["deno"] not in self._renewed):  # Windows doesn't say why, so there a new one is only tried
                self._renew(song, programs["deno"])
                continue
            why = "trust" if DISTRUST in said.lower() else "" if re.search(r"^ERROR", said, re.M) else "damage"
            if why == "damage" and why in tried:
                log.warning("Downloader: yt-dlp ended with %s: %s", code, said[-1500:])
                raise Problem(BLOCKED)
            if not why or why in tried:
                return code, said
            tried.append(why)
            if why == "trust":
                # It brings its own list of whom to trust. Virus scanners and companies that read along on secure connections
                # are only on Windows' list, which in turn can lack others. What works is kept for the next song
                self._windows_trusts = not self._windows_trusts
            else:  # It can't even say what's wrong, so a part of it is missing. Virus scanners do that
                shutil.rmtree(programs["yt-dlp"].parent, ignore_errors=True)
                self._helpers(song)
                self._note(song, "looking")

    def _load_first(self, song: Song, programs: Dict[str, Path], place: Path, urls: List[str], with_cover: bool) -> dict:
        """The first one that can be had: the best one may be only for adults, or not for this country."""
        tries, why = [(url, len(urls) == 1) for url in urls[:3]], None
        for number, (url, anyway) in enumerate(tries, 1):  # these can become more on the way
            try:
                return self._load(song, programs, place, url, with_cover, f"source{number}", anyway)
            except Weak:
                tries.append((url, True))  # better than nothing, once there's no other one left
            except Refused as refused:
                why = why or refused
        if song.url not in urls and str(why) == GONE:  # their link is fine
            why = Problem("dawqol found that song on YouTube, but YouTube doesn’t play it. If you know another link to it there, paste that.")
        raise why

    def _load(self, song: Song, programs: Dict[str, Path], place: Path, url: str, with_cover: bool, name: str, anyway: bool) -> dict:
        """Gets the sound, a weak one only when anyway is set. Returns what there is to know about it, with the name of the "file"."""
        kind, info = read_link(url)[0], {}

        def read(line: str) -> None:
            if line.startswith("INFO "):
                info.update(json.loads(line[5:]))
                if url == song.url:  # for another site's song, that one has said it already
                    song.title, song.artist, _ = describe(info)
                if str(info.get("format_id")).endswith("preview"):
                    raise Problem(f"{NAMES[kind]} only plays a short preview of that one, so dawqol can’t get the song.")
                if weak(info) and not anyway:
                    raise Weak
                self._note(song, "loading", 0)
            elif line.startswith("AT ") and info:  # how much is here, how much it is in all, and how much it might be
                here, whole, about = ([float(part) if re.fullmatch(r"[\d.]+", part) else 0.0 for part in line.split()[1:]] + [0.0] * 3)[:3]
                if whole or about:
                    self._note(song, "loading", 100 * here / (whole or about))
            elif line.startswith("SAVED "):
                info["file"] = Path(json.loads(line[6:])).name

        code, said = self._yt_dlp(song, programs, place, [
            "--match-filters", "!is_live & live_status!=?is_upcoming",
            "-f", SOUND, "-S", BEST[kind], "-N", "4", "--abort-on-unavailable-fragments", "--fixup", "never",
            "-o", f"{name}.%(ext)s", *(["--write-thumbnail", "-o", "thumbnail:cover.%(ext)s"] if with_cover else []),
            "--no-simulate", "--print", "before_dl:INFO %(.{title,uploader,channel,artists,track,album,duration,format_id})j",
            "--print", "after_move:SAVED %(filepath)j", "--progress", "--newline", "--progress-template",
            "download:AT %(progress.downloaded_bytes)s %(progress.total_bytes)s %(progress.total_bytes_estimate)s",
            "--", url,
        ], read)
        if "file" not in info:
            log.warning("Downloader: yt-dlp ended with %s: %s", code, said[-1500:])
            raise why_not(kind, said) if code else Problem("That’s still live. Try again when it’s over.")  # so the match filter let it pass by
        return info

    def _make(self, song: Song, programs: Dict[str, Path], place: Path, info: dict, cover: str) -> Path:
        self._note(song, "making", 0)
        seconds = info.get("duration") if isinstance(info.get("duration"), (int, float)) else 0
        tags, target = {"title": song.title, "artist": song.artist, "album": clean(info.get("album"))}, place / "song.mp3"

        def read(line: str) -> None:
            if line.startswith("out_time_us=") and line[12:].isdigit() and seconds:
                self._note(song, "making", int(line[12:]) / 10_000 / seconds)

        why = ""
        for picture in ((cover, "") if cover else ("",)):  # one that ffmpeg can't handle mustn't cost the song
            code, said = self._start(song, [str(programs["ffmpeg"]), *mp3_arguments(info["file"], picture, tags, target.name)], place, read)
            if code or not target.exists():
                why = FULL if "no space left" in said.lower() else "The sound came down, but it couldn’t be made into an MP3. Try again."
            elif mp3_seconds(target) < 0.8 * seconds - 1:  # the sites only say whole seconds
                why = "Only a part of that song came down. Try again."
            else:
                return target
            log.warning("Downloader: ffmpeg ended with %s: %s", code, said[-1500:])
        raise Problem(why)

    def _save(self, song: Song, made: Path, name: str, note: str) -> None:
        folder = self._folder or downloads_folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if MAC:
                file = put_copy(made, folder, file_name(name))
            else:
                file = free_place(folder, file_name(name))
                put(made, file)
        except OSError as error:
            log.exception("Downloader: could not save into %s", folder)
            if MAC and error.errno == errno.EPERM:  # the person said no when macOS asked. Without the rights to a folder, it's EACCES
                raise Problem(KEPT_OUT) from None
            raise Problem(FULL if error.errno == errno.ENOSPC else "dawqol can’t save into this computer’s Downloads folder. Check it, then try again.") from None
        with self._lock:
            late = song.stopped.is_set()
            if not late:
                song.file, song.step, song.done, song.why = file, "done", 100, note
                song.size, song.when = file.stat().st_size, int(time.time())
                self._make_room()
                self._note_down()
        if late:
            file.unlink(missing_ok=True)
            raise Stopped
        log.info("Downloader: saved a song from %s", NAMES[song.kind])

    def _start(self, song: Song, arguments: List[str], place: Path, read: Callable[[str], None]) -> Tuple[int, str]:
        """Runs a helper in a folder. Hands over each line it prints, and returns its result with what it complained about."""
        complaints = place / "said.txt"
        # yt-dlp is packed like the loader, but no part of it. When it goes by Windows' list of whom to trust, it adds the last one
        around = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1", "DENO_DIR": str(self._home / "cache" / "deno"), "DENO_NO_UPDATE_CHECK": "1",
                  "SSL_CERT_FILE": certifi.where()}
        with open(complaints, "wb") as errors:
            if song.stopped.is_set():
                raise Stopped
            try:
                process = subprocess.Popen(arguments, cwd=str(place), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, env=around,
                                           creationflags=QUIETLY, start_new_session=MAC)  # on a Mac, end() needs it to be on its own
            except OSError as error:
                log.exception("Downloader: a helper doesn't start")
                if getattr(error, "winerror", None) in DAMAGED:  # when a computer goes down, new files can be left full of zeros
                    shutil.rmtree(Path(arguments[0]).parent, ignore_errors=True)
                    raise Problem("A helper program is damaged. Try again, then the loader gets a new one.") from None
                if MAC and error.errno in REFUSED:
                    self._renew(song, Path(arguments[0]))
                    return self._start(song, arguments, place, read)
                raise Problem(BLOCKED if error.errno != errno.ENOSPC else FULL) from None
        song.process = process
        if MAC:
            with suppress(OSError):  # it's over already
                os.setpriority(os.PRIO_PROCESS, process.pid, NICELY)  # what it starts itself gets the same
        try:
            if song.stopped.is_set():  # while it was starting, so _halt() couldn't end it
                raise Stopped
            for line in process.stdout:
                read(line.decode("utf-8", "replace").strip())
            code = process.wait()
        finally:
            end(process)
            process.stdout.close()
            song.process = None
        if song.stopped.is_set():
            raise Stopped
        said = complaints.read_text(encoding="utf-8", errors="replace")
        if MAC and code == -signal.SIGKILL and not said:  # macOS ends a program like that when it doesn't like what's in it, also when it only comes to that part later
            log.warning("Downloader: %s was ended, and didn't say why", Path(arguments[0]).name)
            self._renew(song, Path(arguments[0]))
            return self._start(song, arguments, place, read)
        return code, said

    # The helpers

    def ffmpeg(self) -> Optional[Path]:
        """Its ffmpeg, for Audio Monitor's Export check: only one that it has fetched already, never a new one. From any thread."""
        helper = self._wanted.get("ffmpeg")
        program = self._home / folder_name("ffmpeg", helper) / helper["program"] if helper else None
        return program if program and program.is_file() else None

    def _renew(self, song: Song, program: Path) -> None:
        """Fetches a helper again that a Mac doesn't let run, or a deno that doesn't start, because it may only be damaged. When the new
        one isn't any better, it's not that."""
        if program in self._renewed:
            raise Problem(BLOCKED) from None
        self._renewed.append(program)
        step, done = song.step, song.done
        shutil.rmtree(program.parent, ignore_errors=True)
        self._helpers(song)
        self._note(song, step, done)

    def _sweep(self) -> None:
        """Leaves only the helpers this version needs: no older ones, and nothing of songs that were cut short. yt-dlp's
        notes go too. They only speed up the next song, and would pile up."""
        if self._home.exists():
            needed = {folder_name(name, helper) for name, helper in self._wanted.items()}
            for left in self._home.iterdir():
                if left.name not in needed:
                    if left.is_dir():
                        shutil.rmtree(left, ignore_errors=True)
                    else:
                        with suppress(OSError):  # while a virus scanner reads it. Then it goes at the next start
                            left.unlink()

    def _helpers(self, song: Song) -> Dict[str, Path]:
        programs = {name: self._home / folder_name(name, helper) / helper["program"] for name, helper in self._wanted.items()}
        missing = [name for name, program in programs.items() if not program.exists()]
        self._home.mkdir(parents=True, exist_ok=True)
        whole, here = sum(self._wanted[name]["bytes"] for name in missing), 0
        for name in missing:
            before = here
            self._note(song, "helpers", 100 * before / whole)
            self._fetch(song, name, self._wanted[name], lambda more: self._note(song, "helpers", 100 * (before + more) / whole))
            here += self._wanted[name]["bytes"]
        return programs

    def _fetch(self, song: Song, name: str, helper: dict, tell: Callable[[int], None]) -> None:
        packed, fresh, place = self._home / f"{name}.part", self._home / f"{name}.new", self._home / folder_name(name, helper)
        digest, size = hashlib.sha256(), 0
        try:
            with _open(helper["url"], timeout=30) as reply, open(packed, "wb") as file:
                while chunk := reply.read(1 << 17):
                    size += len(chunk)
                    if size > helper["bytes"]:
                        break
                    digest.update(chunk)
                    file.write(chunk)
                    tell(size)
            if size != helper["bytes"] or digest.hexdigest() != helper["sha256"]:
                log.error("Downloader: %s isn't the file it should be, not using it", name)
                raise Problem("A helper program didn’t arrive in one piece. Try again.")
            for left in (fresh, place):
                shutil.rmtree(left, ignore_errors=True)
            try:
                fresh.mkdir()
                with zipfile.ZipFile(packed) as box:
                    if "member" in helper:
                        with box.open(helper["member"]) as inside, open(fresh / helper["program"], "wb") as outside:
                            shutil.copyfileobj(inside, outside, 1 << 20)
                    elif MAC:
                        unpack(box, fresh)
                    else:
                        box.extractall(fresh)
                if MAC:
                    (fresh / helper["program"]).chmod(0o755)  # or it may not run
            except OSError as error:
                log.exception("Downloader: could not unpack %s", name)
                raise Problem(FULL if error.errno == errno.ENOSPC else BLOCKED) from None
            for tries in range(40, -1, -1):  # virus scanners look at new programs first, and hold them meanwhile
                try:
                    fresh.replace(place)
                    break
                except OSError:
                    if not tries:
                        log.exception("Downloader: something holds on to %s", name)
                        raise Problem(BLOCKED) from None
                    if song.stopped.wait(0.25):
                        raise Stopped from None
        finally:
            shutil.rmtree(fresh, ignore_errors=True)  # only there when it couldn't be unpacked
            with suppress(OSError):  # a virus scanner may still be reading it. Then it goes at the next start
                packed.unlink()


def folder_name(name: str, helper: dict) -> str:
    """With a part of the checksum, so that another build of the same version is another helper."""
    return f"{name}-{helper['version']}-{helper['sha256'][:8]}"


def unpack(box: zipfile.ZipFile, folder: Path) -> None:
    """Also does what Python leaves out, and what a Mac's programs need: some files may run, and some are only links to others in there."""
    links = {}
    for each in box.infolist():
        file, kind = box.extract(each, folder), each.external_attr >> 16  # what the file was on the computer that packed it
        if stat.S_ISLNK(kind):
            links[file] = box.read(each)
        elif kind & 0o111 and not each.is_dir():
            os.chmod(file, 0o755)
    for link, target in links.items():  # at the end, so that nothing is ever written through one
        os.unlink(link)
        os.symlink(target, link)
    for link in links:  # and only once they're all there: where one leads can depend on the others
        if not inside(os.path.realpath(link), os.path.realpath(folder)):
            raise OSError(errno.EINVAL, "a link leads out of the package", link)


def end(process: subprocess.Popen) -> None:
    """Also what it started itself: yt-dlp leaves YouTube's JavaScript to deno."""
    if process.poll() is not None:
        return
    if MAC:  # it's the first of a group of its own (see _start), and the others are what it started
        for sign in (signal.SIGTERM, signal.SIGKILL):  # it may tidy up first. The second one is for whoever stays
            with suppress(OSError):  # mostly because there's nobody left
                os.killpg(process.pid, sign)
            with suppress(subprocess.TimeoutExpired):
                process.wait(1.5)
    if sys.platform == "win32":
        try:
            subprocess.run([str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"), "/T", "/F", "/PID", str(process.pid)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()


def clear_away(folder: Path) -> None:
    """Windows still holds on to a helper's folder for a moment after the helper was ended."""
    for _ in range(12):
        shutil.rmtree(folder, ignore_errors=True)
        if not os.path.exists(folder):  # folder.exists() may raise while it goes, and the song is saved already
            break
        time.sleep(0.25)


def show(file: Path) -> None:
    """Opens the folder with the song picked."""
    if sys.platform == "win32":
        come_forward()
        subprocess.Popen(f'explorer /select,"{file}"' if os.path.exists(file) else f'explorer "{file.parent}"')
    elif MAC:
        def ask_finder():
            try:
                show_in_finder(str(file if os.path.exists(file) else file.parent))
            except Exception:  # nobody else would hear of it
                log.exception("Downloader: Finder doesn't show the song")

        threading.Thread(target=ask_finder, name="show", daemon=True).start()  # that waits for Finder, and whoever calls this also talks to dawqol.com
