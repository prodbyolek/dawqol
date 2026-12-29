"""One look through somebody's folders, for the Cleaner: which files are there twice, which ZIPs are unpacked already, which files are
broken, which are old and unused, and which of them a project needs. It only reads. What happens with all that is decided in
cleaner.py.
"""

from __future__ import annotations

import errno
import hashlib
import io
import logging
import os
import re
import stat
import struct
import sys
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple
from urllib.parse import unquote

from . import checks, packs, system
from .bin import is_mistaken
from .checks import NOT_HERE, Stopped, alike, open_quietly
from .folders import KIND_OF, LINKS, Problem, inside, off_limits, real_path

log = logging.getLogger(__name__)

LISTS = ("duplicates", "packed", "broken", "old")
MATTERS = ("audio", "midi", "project", "pack")  # what folders are about. One that has no cover or text with it is still the same
MOST_FILES, MOST_DEEP, MOST_LINKS = 400_000, 24, 50
DAY = 86400
DAYS = 365
STILL_BUSY = 600  # a file that was written in the last ten minutes may not be finished
OLD_DOWNLOAD = 7 * DAY  # an unfinished download may still go on before that
SILENT_DAMAGE = 30 * DAY  # a file can go bad without its size and time changing, so it's looked at again after that
SWEEP, SWEPT_FILES, SWEPT_FOLDERS = 300, 100, 10  # seconds, and the fewest files and folders that say something, see Search.see_through
HOUR = 3600
# What says which samples it uses: songs, and everything else that a sample can be in
SONGS = {"flp", "als", "rpp", "rpp-bak", "cpr", "npr", "song", "bwproject", "dawproject", "cwp", "sesx", "mmp"}
PRESETS = {"fst", "alc", "adg", "adv", "agr", "amxd", "rtracktemplate", "sfz", "dspreset", "dwp", "dwb", "talsmpl", "uvip", "nfo"}
UNSURE = {"cpr", "npr", "song", "bwproject", "dawproject"}  # in a format of their own: when no name shows up, that says nothing
HARMLESS = {"nfo", "zip"}  # nobody has to hear that one of these couldn't be read: pictures for FL's browser, and most ZIPs have no song in them
SEALED = {"ptx", "ptf", "reason", "rns", "mmpz", "mxprj", "mprj", "xpj"}  # nobody but their own programs can say what these use
# Instruments don't say in plain text what they play, so all that's around them counts as used. Those of MPC and Maschine name
# their sounds without the ending. A big one has its sounds in it, and so do the containers that Kontakt has beside its own
INSTRUMENTS = {"nki", "nkm", "nkb", "nbkt", "exs", "sxt", "akp", "mxgrp", "xpm", "mxprj", "mprj", "xpj"}
CONTAINERS, WITH_SOUNDS = {"ncw", "nkx", "nks", "nkc"}, 8 * 1024 ** 2
PLAYED = {"wav", "aif", "aiff"}  # what instruments play. An MP3 beside one is a demo
MOST_DEMOS = 3  # songs that a library may have in it. More of them are somebody's own
MOST_PARTS = 15  # folders with sounds that are right in it. With more of them it's a collection of libraries
AN_INSTRUMENT = "an instrument beside it"  # what uses a file, when it isn't a song
AROUND = {"instruments", "instrument", "patches", "presets", "programs", "multis"}
# Folders that are one thing, like a plugin with its own pictures and sounds, or a song from a Mac
BUNDLES = (".vst3", ".vst", ".component", ".clap", ".aaxplugin", ".lv2", ".app", ".framework", ".bundle", ".logicx", ".band")
SEALED_BUNDLES = (".logicx", ".band")  # songs that nobody but Logic and GarageBand can read
QUIET_BUNDLES = ()  # and what's no program's either
PROGRAM = re.compile(r"\.(dll|vst3|clap|aaxplugin)$|^unins.*\.exe$", re.I)  # a folder with one of these belongs to a program
RUNS = re.compile(r"(?!.*(setup|install)).*\.exe", re.I | re.S)  # and so does one with a program in it, but not with what installs one
# Folders that programs look after themselves, by what they're always called. Their files belong together, and nothing in them says so.
# Only somebody's own folder can have such a name too: Windows calls it "C:\Users\vital" when their address begins like that. On a Mac that's
# also what Logic and GarageBand keep for all songs, the music in Apple's own player, what programs keep on another drive, and Time Machine's copies
ON_A_MAC, SAID_OTHERWISE = (r"|audio music apps|music/music/media|itunes|library/application support|library/audio/(apple loops|impulse responses)|backups\.backupdb"
                            r"|[\d-]{17}\.(backup|previous|interrupted|inprogress)", r"|\.localized(/|$)") if system.MAC else ("", "")
LOOKED_AFTER = re.compile(r"(^|(?<!/users)/)(image-line/(downloads|directwave|flex|fpc|fl studio/(settings|support|presets/plugin database))|ableton/(factory packs|cloud manager)"
                          r"|xfer( records)?|serum( 2)? presets|vital|native instruments|ni resources|spectrasonics|arturia|izotope|kilohearts|u-he|steinberg|vst3 presets"
                          r"|toontrack|xln audio|eastwest|refx|roland cloud|steamapps|steamlibrary|epic games|gog galaxy|riot games|xboxgames|windowsapps|wpsystem|wudownloadcache|deliveryoptimization|program files( \(x86\))?" + ON_A_MAC + r")(?=/|$" + SAID_OTHERWISE + r")", re.I)
# What somebody made themselves is nowhere else. They call it like this, or it lies beside the song that it's from
OWN_PLACE = re.compile(r"(^|/)(([^/]*[ _-])?(recorded|recordings?|rendered|renders?|bounced|bounces|exports?|exported|mixdowns?|trackouts?|voice memos)([ _-][^/]*)?"
                       r"|(bounce|masters?|mastered|takes|consolidate|freeze)([ _-]?\d+)?|audio files)(?=/)", re.I)
OWN_BESIDE = {"audio", "media", "edits"}  # beside the song. That's where Cubase, Reaper, Studio One and FL put what's recorded for it
WORD = r"(?:(?<![^\W\d_])|(?-i:(?<=[a-z])(?=[A-Z])))"  # where one begins: "_" and digits are letters for \b, and "MyBackup" is two
OWN_NAME = re.compile(WORD + r"((take|rec|recording)[ _-]?\d+$|bounced?(?=[])]|[ _-]*(\(?(v?\d|final)|$))|(mixdown|mastered|(final|rough)[ _-]?mix)(?![^\W\d_]))", re.I)
SPARE = re.compile(r"( ?\(\d{1,2}\)|[ _–—-]+(copy|kopia|kopie|copie|copia|cópia|kopi|kopio|kopya|másolat|копия|копія|副本|複製|コピー|복사본)( ?\(?\d+\)?)?)$|^(copy of|kopia) ", re.I)  # what Windows, Macs and browsers call a copy
SAMPLES = re.compile(r"\bsamples\b", re.I)
SOUNDS = re.compile(r"\b(samples?|sounds?|audio|wavs?|waves?)\b", re.I)  # right in a folder that somebody picked, more names are clear
PASSING = {"downloads", "temp", "tmp", "desktop", "trash"}  # nobody keeps things there on purpose, so a copy in one of these goes first
WHOLE = re.compile(r"[A-Za-z]:[\\/]|[\\/]")  # from the top of a drive, of the network or of a Mac
VARIABLE = re.compile(r"%\w+%")  # %FLStudioUserData%\Presets\...
BACKUP = re.compile(WORD + r"(back[ _-]?ups?|archiv(e|es|ed|um)?|sicherung(en)?|kopie zapasowe)(?![^\W\d_])", re.I)  # two of something is what these are for
COLLECTED = re.compile(r"(^|/)samples/(imported|processed|recorded)/", re.I)  # in a project of Live's, which goes one day with all that's in it
CLOSED = {"windowsimagebackup", "lost+found", "#recycle", "@recycle"}  # what Windows, Linux and drives in a network keep to themselves
HIDDEN = stat.FILE_ATTRIBUTE_HIDDEN  # as in Explorer. Folders with a picture of their own are often marked as the system's
DOTTED = re.compile(r"\.[^._ ]")  # ".git": what programs and Macs keep out of sight. But many call a folder "...new beats", so that it comes first
LINK = 0x400  # Windows: a link, or something that a cloud looks after
DYING = {23, 483, 1117, 1392, 1393}  # Windows: the drive itself can't read it
if system.MAC:
    # What Logic called its songs before, MainStage's, what Safari still loads down, and texts
    SEALED_BUNDLES, QUIET_BUNDLES = (*SEALED_BUNDLES, ".logic", ".lso", ".concert"), (".download", ".pkg", ".rtfd", ".key", ".pages", ".numbers")
    BUNDLES = tuple({*BUNDLES, *system.BUNDLES, *SEALED_BUNDLES, *QUIET_BUNDLES})
    PROGRAM = re.compile(r"\.(dll|dylib|vst3?|component|clap|aaxplugin|framework|plugin)$|^unins.*\.exe$", re.I)
    RUNS = re.compile(r"(?!.*(setup|install)).*\.(exe|app)", re.I | re.S)
    DOTTED = re.compile(r"\.")  # Finder shows none of these. "._kick.wav" holds the tags of "kick.wav" on a drive that can't keep them itself, so it's no leftover there
    CLOSED |= {"network trash folder", "temporary items", "system volume information"}
    SEALED |= {ending[1:] for ending in SEALED_BUNDLES}  # one can be a file too: what iCloud leaves of it (GHOST), or what older versions wrote
    PRESETS |= {"exs"}  # Logic's instruments do say what they play, and that can be anywhere: Logic keeps them all in a folder of its own
KEPT_BESIDE = re.compile(r"(audio|rendered|movie|freeze) files(\.nosync)?|samples|sampler instruments|impulse responses|recycle audio", re.I)  # where Logic and Pro Tools put what a song needs
GHOST = re.compile(r"\.(.+)\.icloud", re.I | re.S)  # what's only in iCloud leaves ".kick.wav.icloud" behind, until macOS 14
ELSEWHERE = re.compile(r"/(/|net/|network/)", re.I)  # on a Mac: computers in the network, by their names. The first one is how a PC writes them
IN_CLOUDS = re.compile(r"/library/(mobile documents|cloudstorage)/", re.I)  # iCloud's folders on a Mac, and those of all others
ACCOUNT = re.compile(r"(/library/cloudstorage/[^/@-]+)-[^/]*@[^/]*", re.I)  # "GoogleDrive-somebody@gmail.com"
CLOUD_NAMES = {"googledrive": "Google Drive", "protondrive": "Proton Drive", "synologydrive": "Synology Drive"}
DEVICE_ERROR = 83  # a Mac's EDEVERR
OTHER_HALF = "/System/Volumes/Data"  # where a Mac's drive has all that isn't macOS itself, see where_it_is()

Folder = Tuple[int, str]  # a location's number and what's below it


@dataclass
class Item:
    __slots__ = ("id", "location", "top", "place", "size", "written", "made", "touched", "swept", "kind")
    id: int
    location: int
    top: str  # the location's folder
    place: str  # where it is in there, with "/"
    size: int
    written: int  # st_mtime_ns
    made: float  # when it was written or put there
    touched: float  # and when it was last opened, if that's later
    swept: bool  # that was something which went through everything, like a virus scan: see Search.see_through
    kind: str

    @property
    def path(self) -> str:
        return os.path.join(self.top, self.place.replace("/", os.sep))

    @property
    def folder(self) -> Folder:
        return self.location, self.place.rpartition("/")[0]

    @property
    def name(self) -> str:
        return self.place.rpartition("/")[2]

    @property
    def last(self) -> float:
        """When it was last used, as far as anybody can tell."""
        return self.made if self.swept else self.touched


@dataclass
class Group:
    id: int  # the number of its first copy, so that no other search has the same one
    copies: List[int]  # the best one to keep comes first
    size: int
    keep: int
    chosen: bool = False  # somebody said themselves which one that is


class Packed(NamedTuple):
    """A ZIP that's unpacked already."""
    at: packs.Unpacked
    folder: Folder  # the one that all of it is in
    spare: bool  # nobody would miss the ZIP


@dataclass
class Found:
    when: int = 0
    days: int = DAYS
    looked: Tuple[str, ...] = ()
    tops: Dict[int, str] = field(default_factory=dict)  # location -> where it really is. Only of those that were there
    numbers: range = range(0)  # what this search could give to files. No other one has any of them
    items: Dict[int, Item] = field(default_factory=dict)
    groups: Dict[int, Group] = field(default_factory=dict)
    group_of: Dict[int, int] = field(default_factory=dict)
    packed: Dict[int, Packed] = field(default_factory=dict)
    broken: Dict[int, Tuple[str, str]] = field(default_factory=dict)
    old: Dict[int, None] = field(default_factory=dict)
    used: Dict[int, str] = field(default_factory=dict)  # by which project
    own: Set[int] = field(default_factory=set)  # what somebody recorded or rendered themselves, as far as names tell
    wanted: Dict[str, str] = field(default_factory=dict)  # what was cleaned before -> which project misses it
    files: Counter = field(default_factory=Counter)  # location -> how many files there are
    sizes: Counter = field(default_factory=Counter)  # and how big they are together
    filled: Dict[Folder, Counter] = field(default_factory=dict)  # folder -> kind -> how many files are right in it
    projects: int = 0  # songs that were read
    presets: int = 0  # and presets, instruments and such
    unread: int = 0  # what couldn't be, so nobody knows what it uses
    shut: Set[str] = field(default_factory=set)  # the paths of those, but not of instruments whose sounds aren't beside them. And folders that couldn't be opened
    closed: List[str] = field(default_factory=list)  # the songs among them that their own program can still open
    elsewhere: List[str] = field(default_factory=list)  # more folders whose songs counted
    away: List[str] = field(default_factory=list)  # those that weren't there
    skipped: int = 0  # files and folders that couldn't be looked at
    beside: int = 0  # files that count as used because of an instrument beside them
    cloud: int = 0  # files that are only in a cloud
    online: int = 0  # songs that are, also those that aren't in the lists
    failing: int = 0  # files that the drive couldn't read
    programs: List[Folder] = field(default_factory=list)  # folders of programs and plugins, which were left out
    missing: List[int] = field(default_factory=list)  # locations that weren't there
    full: bool = False
    opened: Set[int] = field(default_factory=set)  # what somebody looked at from the page since. That's no use of it
    back: int = 0  # how many files were put back since. They aren't in the lists
    reads: Set[int] = field(default_factory=set)  # folders of the page whose songs counted, without anything in them being listed
    samplers: int = 0  # songs with one that nobody else can look into
    noted: Set[int] = field(default_factory=set)  # sounds that Live has notes about, which can be somebody's own work: how it's warped, say


def node_of(path: str) -> Tuple[int, int, str]:
    """What tells a file from every other one, whatever name it's reached by. A few drives have no numbers for their files, but there
    only a link can lead to one twice."""
    seen = os.stat(path)
    return seen.st_dev, seen.st_ino, "" if seen.st_ino else system.key(os.path.realpath(path))


def tracks_opening(path: str) -> bool:
    """Whether Windows notes when a file was last opened. Many turn it off, and on drives that a Mac can write to as well (exFAT) nobody
    promises it. Then only writing and copying count. A Mac's own drives only note the first time after a file was written
    (APFS_FEATURE_STRICTATIME in Apple's File System Reference), so it's the same there."""
    if sys.platform != "win32":
        return False
    import ctypes
    import winreg

    kind = ctypes.create_unicode_buffer(40)
    if not ctypes.windll.kernel32.GetVolumeInformationW(os.path.splitdrive(path)[0] + os.sep, None, 0, None, None, None, kind, 40) or kind.value not in ("NTFS", "ReFS"):
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return winreg.QueryValueEx(key, "NtfsDisableLastAccessUpdate")[0] & 3 in (0, 2)
    except OSError:
        return False


def marks_of(found: os.stat_result) -> int:
    """How Windows marks files: HIDDEN, NOT_HERE and others. A Mac has marks of its own for those two."""
    if system.MAC:
        return HIDDEN * system.is_marked_hidden(found) | NOT_HERE * system.only_in_cloud(found)
    return getattr(found, "st_file_attributes", 0)


def is_hidden(name: str, found: os.stat_result) -> bool:
    return bool(marks_of(found) & HIDDEN or DOTTED.match(name))


def put_there(found: os.stat_result) -> float:
    """When a file was written, or came to where it is. A copy has the time of what it was made from."""
    return max(found.st_mtime, getattr(found, "st_birthtime", found.st_ctime if sys.platform == "win32" else 0))


def last_use(found: os.stat_result) -> float:
    return max(put_there(found), found.st_atime)


def noted_use(path: str, found: os.stat_result) -> float:
    """What a Mac knows about the last use of a file beside its dates. Finder's copies have both of them from what they were made of, so a
    pack that came last week looks as old as the day it was made. But its folder knows when it came ("Date Added"). On a drive that
    doesn't, it's when anything about the file changed last, or when it was first read. And what somebody opened in Finder has a note
    about that. Nobody promises how it's written, so it only counts when it can be a time."""
    came, opened, now = checks.told(path, checks.CAME_HERE), checks.note_of(path, "com.apple.lastuseddate#PS"), time.time()
    when, used = (struct.unpack("=qq", each)[0] if len(each) == 16 else 0 for each in (came, opened))
    if when <= 0:  # drives for Windows (exFAT) only know when what's in it changed. Then nobody can say when it came, and that can be today
        when = max(found.st_ctime, found.st_atime) if found.st_ctime > found.st_mtime else now
    return max(when, used if used < now + DAY else 0)


def is_alias(path: str) -> bool:
    """Whether a file is one of Finder's own links. For everybody else it's a file that's called like what it leads to, with nothing good in it."""
    return bool(int.from_bytes(checks.note_of(path, "com.apple.FinderInfo")[8:10], "big") & 0x8000)  # kIsAlias among its finderFlags


def real_name(name: str) -> str:
    """What a file is called that's only in iCloud, see GHOST."""
    ghost = GHOST.fullmatch(name) if system.MAC else None
    return ghost.group(1) if ghost else name


def kept_as(path: str) -> str:
    """What stands for a file among what was read before (readings.py). A Mac's drive can have a "Beat.flp" and a "beat.flp" that use other samples, so there
    it's the path as it is."""
    return path if system.MAC else system.key(path)


def key_of(what: str, path: str, size: int, written: int) -> tuple:
    return what, kept_as(path), size, written


def drive_fails(error: OSError) -> bool:
    return error.errno == errno.EIO or getattr(error, "winerror", 0) in DYING or system.MAC and error.errno == DEVICE_ERROR


def called(path: str) -> str:
    """What the page calls a folder or a file somewhere. A Mac has somebody's address in the name of their Google Drive, and calls iCloud Drive
    "com~apple~CloudDocs", which Finder shows nobody."""
    name = os.path.basename(path)
    if system.MAC and os.path.dirname(path).lower().endswith("/library/cloudstorage"):
        name = name.partition("-")[0]
        return CLOUD_NAMES.get(name.lower(), name)
    return "iCloud Drive" if system.MAC and name.lower() == "com~apple~clouddocs" else name


def where_it_is(path: str) -> str:
    """real_path(), also for the two halves of a Mac's drive: "/Users" is the folder in "/System/Volumes/Data" (/usr/share/firmlinks), and no link that
    os.path.realpath knows of. A song that names a sample that way means the one in the page's folder."""
    path = real_path(path)
    if system.MAC and path.startswith(OTHER_HALF + "/"):
        try:
            return path[len(OTHER_HALF):] if os.path.samefile(path, path[len(OTHER_HALF):]) else path
        except OSError:
            pass
    return path


# Why a Mac doesn't say what's in a folder. The first one is about its Privacy & Security, the second about rights of the usual kind
REFUSED = "macOS doesn’t let dawqol look into “{}”. Allow it in System Settings › Privacy & Security › Files & Folders, then try again."
SOMEBODY_ELSES = "Your account on this Mac isn’t allowed to look into “{}”. Change that in Finder, under “Get Info”, then try again."
ONLINE = "“{}” is only in a cloud. Open it in Finder once, then try again."


def why_shut(error: OSError, folder: str) -> str:
    """What to say when a folder can't be listed, or nothing when a Mac has no reason of its own."""
    why = {errno.EPERM: REFUSED, errno.EACCES: SOMEBODY_ELSES, errno.EDEADLK: ONLINE}.get(error.errno, "") if system.MAC else ""
    return why.format(called(folder) or folder)


def entries_of(folder: str) -> List[os.DirEntry]:
    """What's in a folder. One that's only in a cloud isn't fetched for that: listing it would do so, and that's what a Mac says too when a thread doesn't
    want it."""
    if system.MAC and system.only_in_cloud(os.stat(folder)):
        raise OSError(errno.EDEADLK, "only in a cloud")
    with os.scandir(folder) as entries:
        return list(entries)


class Search:
    """on() raises Stopped, and tell(step, done, total) says how far it is. protected(item): somebody wants it to stay, whatever is
    found. elsewhere: more folders whose projects count. cache: what was read before. first: the first number for what it finds:
    no other search may have given it to something else. gone: what was cleaned before."""

    def __init__(self, locations: List[dict], look: Iterable[str], days: int, protected: Callable[[Item], bool], elsewhere: List[str],
                 cache: dict, on: Callable[[], None], tell: Callable[[str, int, int], None], first: int = 1, gone: Iterable[str] = ()):
        self.locations, self.protected, self.elsewhere, self.cache, self.on, self.tell = locations, protected, elsewhere, cache, on, tell
        self.found = Found(when=int(time.time()), days=days, elsewhere=elsewhere, looked=tuple(each for each in LISTS if each in look), numbers=range(first, first + MOST_FILES))
        self.now = time.time()
        self.projects: Dict[str, Tuple[int, int]] = {}  # path -> size and time
        self.unpacked: Dict[str, Tuple[int, int]] = {}  # the same for what came out of ZIPs. Not all of it is something that's listed
        self.instruments: Counter = Counter()  # folder -> how many are in it that don't say what they play
        self.telling: Dict[str, Folder] = {}  # those that may say it, and their folders
        self.sounds: Set[Folder] = set()  # folders with sounds
        self.songs: Counter = Counter()  # folder -> how many songs are in it
        self.titles: Set[str] = set()  # of the songs. What's rendered from one is called like it
        self.lived_in: Counter = Counter()  # location -> how many of its files songs use that are elsewhere
        self.with_songs: Set[Folder] = set()  # folders with sounds that belong to the song which plays them
        self.sampled: Dict[Folder, Set[str]] = defaultdict(set)  # folder -> the ones in it that are called "Samples" or so
        self.links: List[str] = []  # to folders somewhere else
        self.sealed: Dict[Folder, List[str]] = defaultdict(list)  # on a Mac: folder -> the songs in it that nobody else can read, see beside_sealed
        self.refused: Dict[str, str] = {}  # folders that a Mac doesn't let us look into, and what to say about that
        self.news = 0  # how many things had to be read
        self.tops: Set[str] = set()  # of the locations
        self.own: Set[Tuple[str, int]] = set()  # the same as known_as() gives them
        self.seen: Set[Tuple[str, int]] = set()  # the folders that were looked through: each one is only once
        self.system, self.holding = (set(map(system.key, paths)) for paths in off_limits())
        self.real: Dict[str, str] = {}  # of paths that projects name: where that really is, or "" when nothing's there
        self.sweeps: Set[int] = set()  # when something went through everything, see see_through
        self.gone = {alike(path): path for path in gone}
        self.gone_names = {path.rpartition(os.sep)[2] for path in self.gone}

    def run(self) -> Found:
        found, look = self.found, self.found.looked
        for key in [key for key, value in self.cache.items() if key[0] == "check" and value[1] < self.now - SILENT_DAMAGE]:
            del self.cache[key]
        self.tell("listing", 0, 0)
        self.walk_all()
        found.used = self.needed(found.items)
        played = [(found.items[number], by) for number, by in found.used.items() if by != AN_INSTRUMENT]
        found.beside = len(found.used) - len(played)
        self.with_songs = {item.folder for item, by in played if self.is_with_its_song(item, by)}
        self.lived_in = Counter(item.location for item, _ in played if item.folder not in self.with_songs)
        found.wanted = {path: by for path, by in found.wanted.items() if not os.path.lexists(path)}
        self.see_through()
        if "duplicates" in look:
            self.find_copies()
        if "packed" in look:
            self.find_packed()
        if "broken" in look:
            self.find_broken()
        if "old" in look:
            self.find_old()
        self.forget()
        listed = {*found.group_of, *found.packed, *found.broken, *found.old}
        found.items = {number: item for number, item in found.items.items() if number in listed}
        found.used = {number: by for number, by in found.used.items() if number in listed}
        self.find_songs()
        found.own = {number for number in (*found.broken, *found.old) if self.is_own(found.items[number])}
        return found

    def needed_now(self) -> Dict[str, str]:
        """What's in the folders by now: path -> what needs it, or "". Since the search a project may have come or changed, or the sound that
        one used went from somewhere else. So all of that is worked out again. Only projects that weren't read yet have to be."""
        self.walk_all()
        items = self.found.items
        needed, now = self.needed(items), {}
        for number, item in items.items():
            key = system.key(item.path)
            now[key] = needed.get(number) or now.get(key, "")  # two files can have the same one, on a drive that tells big letters from small ones
        return now

    # What's there

    def walk_all(self, everything: bool = True) -> None:
        """everything=False: only what tells which files are needed. That's all that counts elsewhere."""
        found = self.found
        found.tops = {location["id"]: real_path(location["path"]) for location in self.locations}
        self.tops, self.own = set(map(system.key, found.tops.values())), set(map(checks.known_as, found.tops.values()))
        for number, top in found.tops.items():
            self.on()
            self.walk(number, top, everything)
        refused = [self.refused[top] for top in found.tops.values() if top in self.refused]
        if everything and refused:  # it's there, and somebody can do something about it. As one that's missing they'd look for its drive
            raise Problem(refused[0])
        for number in found.missing:
            del found.tops[number]
        if everything and not found.tops:
            raise Problem("Your folders aren’t there right now. If they’re on another drive, connect it, then search again.")
        waiting, linked = self.elsewhere, False
        while waiting or not linked:
            for place in sorted(set(map(where_it_is, waiting)), key=len):  # the bigger ones first
                self.on()
                if checks.known_as(place) in self.seen or linked and self.is_too_much(place):
                    continue
                if os.path.isdir(place) or checks.is_shut(place):
                    self.walk(0, place, everything=False)
                elif not linked:
                    found.away.append(place)
            waiting, linked, self.links = self.links, True, []

    def is_too_much(self, place: str) -> bool:
        """Whether a link leads to what holds everything, or to what's the system's own."""
        key = system.key(place)
        if system.MAC and IN_CLOUDS.search(place):  # somebody's own things, in the middle of the system's
            return False
        return key in self.holding or os.path.dirname(key) == key or system.MAC and place in ("/Volumes", system.drive_of(place)) or any(inside(key, each) or inside(each, key) for each in self.system)

    def walk(self, number: int, top: str, everything: bool) -> None:
        found, waiting = self.found, [("", 0, everything)]
        while waiting:
            self.on()
            place, depth, listed = waiting.pop()
            here = os.path.join(top, *place.split("/")) if place else top
            mark = checks.known_as(here)
            if mark in self.seen or mark[0] in self.system or place and mark in self.own:
                continue
            self.seen.add(mark)
            try:
                entries = entries_of(here)
            except OSError as error:
                found.shut.add(here)  # there can be songs in it
                why = why_shut(error, here)
                if why:
                    self.refused[here] = why
                if listed and not place:
                    found.missing.append(number)
                    continue
                found.skipped += listed
                if not self.is_windows_own(here):
                    self.cant_read(here, closed=True)
                continue
            if listed and self.is_programs(here, place, entries):
                found.programs.append((number, place))
                listed = False  # nothing in it is somebody's own. A project beside a plugin still counts, for what it uses
            if listed and is_mistaken(here):
                found.skipped += 1
                listed = False
            names = [entry.name for entry in entries]
            notes = {system.key(name[:-4]) for name in names if name[-4:].lower() == ".asd"} if listed else set()
            sounds = beside(names) if notes else set()
            for entry in entries:
                try:
                    shown = listed and not is_hidden(real_name(entry.name), entry.stat(follow_symlinks=False))  # a hidden song still needs its sounds
                    inner = self.note(number, top, place, entry, sounds, notes, shown)
                except OSError:  # it went away meanwhile
                    found.skipped += listed
                    continue
                if inner and depth < MOST_DEEP:
                    waiting.append((inner, depth + 1, shown))
                elif inner:
                    found.skipped += listed
            if listed:
                self.tell("listing", len(found.items), 0)

    @staticmethod
    def is_windows_own(here: str) -> bool:
        """Whether nobody misses a folder that can't be opened: every drive has a hidden one like that. Or it went away meanwhile."""
        try:
            name = os.path.basename(here)
            return is_hidden(name, os.stat(here)) or name.lower() in CLOSED or bool(LOOKED_AFTER.search(here.replace(os.sep, "/")))
        except OSError as error:
            return isinstance(error, FileNotFoundError) if system.MAC else len(here) < 248  # of a path that's too long for most programs Windows says that it isn't there

    @staticmethod
    def is_programs(here: str, place: str, entries: list) -> bool:
        """Whether a folder belongs to a program. In Downloads there's one now and then."""
        if LOOKED_AFTER.search(here.replace(os.sep, "/")):
            return True
        if not place or os.path.basename(here).lower() in PASSING:
            return False
        names = [entry.name for entry in entries]
        return any(map(PROGRAM.search, names)) or any(map(RUNS.fullmatch, names)) and not any(checks.ending(name) in SONGS for name in names)

    def note(self, location: int, top: str, place: str, entry, sounds: Set[str], notes: Set[str], listed: bool) -> str:
        """Notes a file. For a folder that has to be looked through too: where it is. sounds: what's beside it, for Live's notes. notes: what
        those are about."""
        name, found = entry.name, self.found
        if name.upper() == "$RECYCLE.BIN" or name.lower().startswith(".trash"):
            return ""
        seen = entry.stat(follow_symlinks=False)
        flags = marks_of(seen)
        if (flags & LINK or not flags) and (entry.is_symlink() or getattr(seen, "st_reparse_tag", 0) in LINKS):
            self.links += [entry.path] if len(self.links) < MOST_LINKS and not flags & HIDDEN else []  # hidden ones are the system's own
            return ""
        inner = f"{place}/{name}" if place else name
        if entry.is_dir(follow_symlinks=False):
            if name.lower().endswith(BUNDLES):
                song = name.lower().endswith(SEALED_BUNDLES)
                if song:  # nobody but Logic and GarageBand can say what those use, and there's neither of them for a PC
                    self.cant_read(entry.path, closed=sys.platform != "win32")
                if song and system.MAC:  # where they're at home. What's rendered from one is called like it, and what it plays can be beside it
                    self.titles.add(alike(stem(name)))
                    self.sealed[location, place].append(name)
                if listed and not song and not name.lower().endswith(QUIET_BUNDLES):
                    found.programs.append((location, inner))
                return ""
            if SAMPLES.fullmatch(name) if place else SOUNDS.search(name):
                self.sampled[location, place].add(inner)
            return inner
        if system.MAC and not stat.S_ISREG(seen.st_mode):  # a hidden link, or what two programs talk through: opening that would never end
            return ""
        path, away, real = entry.path, bool(flags & NOT_HERE), real_name(name)
        if real != name:
            path, away, name = os.path.join(os.path.dirname(path), real), True, real
        end = checks.ending(name)
        if not name.startswith("._"):
            self.mind((location, place), path, end, seen, away)
        if not listed or end == "asd" and not name.startswith("._") and not is_left(name, sounds):  # Live's notes go with the sound that they're about
            return ""
        found.files[location] += 1
        found.sizes[location] += seen.st_size
        kind = "leftover" if name.startswith("._") or end in checks.UNFINISHED or end in checks.PAUSED or end == "asd" else KIND_OF.get(end, "")
        if not kind:
            return ""
        found.filled.setdefault((location, place), Counter())[kind] += 1
        if away:
            found.cloud += 1
        elif len(found.items) >= MOST_FILES:
            found.full = True
        else:
            number = found.numbers[len(found.items)]
            found.items[number] = Item(number, location, top, inner, seen.st_size, seen.st_mtime_ns, put_there(seen), last_use(seen), False, kind)
            if system.key(name) in notes:
                found.noted.add(number)
        return ""

    def mind(self, folder: Folder, path: str, end: str, seen: os.stat_result, away: bool) -> None:
        """Notes what tells which files are needed."""
        if end in SONGS or end in PRESETS or end == "zip":  # many keep finished songs in one
            if not away or key_of("uses", path, seen.st_size, seen.st_mtime_ns) in self.cache:
                self.projects[path] = seen.st_size, seen.st_mtime_ns
            elif end not in HARMLESS:
                self.found.online += end in SONGS
                self.cant_read(path, closed=end in SONGS)
        if end in SEALED:
            self.cant_read(path, closed=True)
            if system.MAC:
                self.sealed[folder].append(os.path.basename(path))
        if end in SONGS or end in SEALED:
            self.songs[folder] += 1
            self.titles.add(alike(stem(os.path.basename(path))))
        if end in INSTRUMENTS:
            self.instruments[folder] += end not in SEALED and end not in PRESETS  # the first ones are counted already, the others may say it
            if end in PRESETS:
                self.telling[path] = folder
        if end in PLAYED or end in CONTAINERS or end in INSTRUMENTS and seen.st_size >= WITH_SOUNDS:
            self.sounds.add(folder)

    def cant_read(self, path: str, closed: bool, name: str = "") -> None:
        """Counts something of which nobody knows what it uses. closed: it's a song that its own program can still open. name: what the page
        calls it."""
        self.found.unread += 1
        self.found.shut.add(path)
        if closed:
            self.found.closed.append(name or called(path))

    # Who needs it

    def needed(self, items: Dict[int, Item]) -> Dict[int, str]:
        """number -> what uses it. One that's needed and isn't marked could be lost, one that's marked and isn't needed only stays:
        where a name could mean several files, all of them count."""
        used: Dict[int, str] = {}
        self.named: Dict[str, List[Item]] = defaultdict(list)
        for item in items.values():
            self.named[alike(item.name)].append(item)
            for letter in filter(item.name.__contains__, "\\:") if system.MAC else ():  # what's between two folders for projects from a PC. And "Beat 4/4.wav" in Finder is "Beat 4:4.wav" on the drive
                self.named[alike(item.name.rpartition(letter)[2])].append(item)
        for at, (path, (size, written)) in enumerate(self.projects.items()):
            self.on()
            self.tell("projects", at, len(self.projects))
            own = alike(path)
            for item in self.meant(path, self.names_in(path, size, written)):
                if alike(item.path) != own:
                    used.setdefault(item.id, os.path.basename(path))
        for item, song in self.beside_sealed(items):
            used.setdefault(item.id, song)
        for item in self.played(items):
            used.setdefault(item.id, AN_INSTRUMENT)
        return used

    def names_in(self, path: str, size: int, written: int) -> Iterable[str]:
        end, some = checks.ending(path), set()

        def work() -> Iterable[str]:
            if end == "zip":
                return self.read(path, lambda file: checks.uses_in_zip(file, SONGS, self.on))
            if size > checks.MOST_PROJECT:
                raise OverflowError
            # All at once: as long as it's open its DAW can't put a new one in its place. And no more than there is: Python makes room for all of it
            data = self.read(path, lambda file: file.read(os.fstat(file.fileno()).st_size + 1))
            names = checks.uses(io.BytesIO(data), len(data), self.on, some)
            if (end in ("flp", "fst") or not names) and checks.check(io.BytesIO(data), "a." + end, len(data), self.on):
                raise EOFError  # it's cut off, or there's nothing in it
            return names | {"$"} if end == "sfz" and b"$" in data else names

        try:
            names = self.once("uses", path, size, written, lambda: frozenset(map(sys.intern, work())))
        except Stopped:
            raise
        except Exception as error:  # it's damaged, too big, open in a way that nobody else may read it, or in a format of its own
            if not isinstance(error, (OSError, OverflowError, EOFError, MemoryError, checks.zlib.error, checks.zipfile.BadZipFile)):
                log.exception("A project couldn't be read")
            if end not in HARMLESS:
                self.cant_read(path, closed=end in SONGS and (isinstance(error, (OSError, OverflowError, MemoryError)) or checks.is_written(path)))
            return some  # what it names before the damage still counts
        if not names and path in self.telling:
            self.instruments[self.telling.pop(path)] += 1  # it doesn't after all
        if end in UNSURE and not names or "$" in names:  # an .sfz can put names together by itself: "kick $NUMBER.$TYPE"
            self.cant_read(path, closed=end in SONGS)
        elif end in SONGS:
            self.found.projects += 1
        else:
            self.found.presets += end not in HARMLESS
        self.found.samplers += "?" in names and end in SONGS
        return names

    def meant(self, project: str, names: Iterable[str]) -> Iterable[Item]:
        """The files that a project's names mean. Live writes each one twice, from the project's folder and from the drive's top."""
        bases = [os.path.dirname(project)]
        for _ in range(3):  # Live names its samples from the project's folder, which is above its sets and backups
            bases.append(os.path.dirname(bases[-1]))
        loose, known = [], defaultdict(list)
        for name in names:
            for text in {name, unquote(name)} if "%" in name else (name, self.really(name)) if "~" in name and WHOLE.match(name) else (name,):  # KICK01~1.WAV
                parts = [alike(part) for part in re.split(r"[\\/]+", text) if part not in ("", ".", "..") and not VARIABLE.fullmatch(part)]
                there, gone = (self.named.get(parts[-1]), parts[-1] in self.gone_names) if parts else (None, False)
                if not there and not gone:
                    continue  # nothing here is called that
                whole = bool(WHOLE.match(text))
                below = text.replace("\\", os.sep)  # in a song that was made on Windows
                paths = {alike(os.path.normpath(text))} if whole else {alike(os.path.normpath(os.path.join(base, below))) for base in (bases if len(parts) > 1 else bases[:1])}
                for path in paths & self.gone.keys() if gone else ():
                    self.found.wanted.setdefault(self.gone[path], os.path.basename(project))
                if not there:
                    continue
                hits = [item for item in there if alike(item.path) in paths]
                if whole and not hits:
                    real = self.really(text)  # over a link, say
                    hits = [item for item in there if real and alike(item.path) == alike(real)]
                    if real and not hits:
                        known[parts[-1]].append(parts)  # it's somewhere else, so nothing here is needed for it
                        continue
                if hits:
                    known[parts[-1]].append(parts)
                    yield from hits
                else:
                    first = alike(os.path.join(bases[0], parts[-1]))  # FL looks for it beside the song, before anywhere else
                    yield from (item for item in there if alike(item.path) == first)
                    loose.append((parts, whole, text.startswith(".."), there))
        for parts, whole, outside, there in loose:  # it moved, or the DAW looks for it in folders of its own
            # The other way to write it was there, so it's that one. But "../Other song/Samples/kick.wav" is never one of the song's own
            if not any(ends_alike(parts, others) and (len(others) > 1 or not whole) and (len(others) >= len(parts) or not outside) for others in known[parts[-1]]):
                yield from closest(parts, there)

    def really(self, path: str) -> str:
        """Where a path leads, or "" when nothing's there. A drive that isn't there is only asked once: that can take long."""
        path = os.path.normpath(path)
        if system.MAC and (not path.startswith(os.sep) or ELSEWHERE.match(path)):  # it's from a PC, or on another computer: see below
            return ""
        if path not in self.real:
            drive = system.drive_of(path) if system.MAC else os.path.splitdrive(path)[0] + os.sep
            if drive not in self.real:
                # Somebody else's song can name a computer anywhere on the internet. Asking for a file there would log in to it
                strange = drive.startswith(2 * os.sep) and drive.lower() not in {os.path.splitdrive(each)[0].lower() + os.sep for each in (*self.tops, *self.elsewhere)}
                self.real[drive] = drive if not strange and os.path.isdir(drive) else ""
            self.real[path] = where_it_is(path) if self.real[drive] and os.path.isfile(path) else ""
        return self.real[path]

    def beside_sealed(self, items: Dict[int, Item]) -> Iterable[Tuple[Item, str]]:
        """What belongs to a song that nobody else can read, by where it is. A song of Logic isn't always all in one: "Song/Audio Files" can be
        beside "Song/Song.logicx", and Pro Tools always does it like that. So does what such a song is called like, but not all of a location."""
        known: Dict[Folder, str] = {}

        def song_of(folder: Folder) -> str:
            if folder not in known:
                (location, place), (around, _, last) = folder, folder[1].rpartition("/")
                own = [song for song in self.sealed.get(folder, ()) if alike(song).startswith(alike(last))]
                others = self.sealed.get((location, around), []) if KEPT_BESIDE.fullmatch(last) else []
                known[folder] = (own or others or [song_of((location, around))])[0] if place else ""
            return known[folder]

        return [(item, song_of(item.folder)) for item in items.values() if song_of(item.folder)] if self.sealed else []

    def played(self, items: Dict[int, Item]) -> Iterable[Item]:
        """What's around the instruments that don't say what they play: the whole library, as far as that can be told."""
        whole: Set[Folder] = set()
        beside: Set[int] = set()  # locations that are such a folder themselves. They can hold everything else too, so not all of it counts
        sounding = {(location, each) for location, place in self.sounds for each in (place, *above(place))}
        parts_of = Counter((location, place.rpartition("/")[0]) for location, place in sounding if place)  # folder -> how many right in it have sounds
        singing: Counter = Counter()  # folder -> how many folders with songs are in it. Of a whole location the songs count
        for (location, place), count in self.songs.items():
            singing.update({(location, each): 1 if each else count for each in (place, *above(place))})
        for (location, place), count in self.instruments.items():
            parts = place.split("/") if place else []
            ups = [(location, "/".join(parts[:at])) for at in range(len(parts) + 1)]  # from the location down to its own folder
            passing_by = os.path.basename(self.found.tops.get(location, "")).lower() in PASSING
            could = [singing[each] <= MOST_DEMOS and not (at == 0 and passing_by) or 0 < at >= len(parts) - 1 for at, each in enumerate(ups)]  # be all of its library
            up = next((at for at in range(len(parts), 0, -1) if could[at] and self.sampled.get(ups[at])), None)
            if up is None:
                up = next((at for at, part in enumerate(parts) if could[at] and part.lower() in AROUND), len(parts))
            for _ in range(2):  # "Kit/Battery" is beside "Kit/WAV", and nothing says so. But "Samples/Battery" is beside every pack there is
                if up and could[up - 1] and ups[up] not in sounding and parts_of[ups[up - 1]] <= MOST_PARTS:
                    up -= 1
            library = {ups[up]}
            if not up:
                beside.add(location)
                library = {(location, each) for each in (*parts[:1], *(self.sampled.get(ups[0], ()) if could[0] else ()))}
            whole |= library
            if not library & sounding and (up or ups[0] not in self.sounds):  # its sounds are somewhere else
                self.found.unread += count
        known: Dict[Folder, bool] = {(location, ""): location in beside for location in {item.location for item in items.values()}}

        def counts(folder: Folder) -> bool:
            if folder not in known:
                above = folder[0], folder[1].rpartition("/")[0]
                known[folder] = folder in whole or bool(above[1]) and counts(above)
            return known[folder]

        return [item for item in items.values() if counts(item.folder)] if whole or beside else []

    # Reading

    def once(self, what: str, path: str, size: int, written: int, work: Callable[[], Any]) -> Any:
        """What was read before doesn't have to be read again, as long as the file is the same."""
        key = key_of(what, path, size, written)
        if key not in self.cache:
            self.cache[key] = work()
            self.news += 1
        return self.cache[key]

    @staticmethod
    def read(path: str, work: Callable) -> Any:
        with open_quietly(path) as file:
            return work(file)

    def glance(self, item: Item) -> bytes:
        def work(file):
            digest = hashlib.blake2b(digest_size=16)
            for at in sorted({0, max(0, item.size // 2 - 8192), max(0, item.size - 16384)}):
                digest.update(checks.read_at(file, at, 16384))
            return digest.digest()

        path = item.path
        return self.once("glance", path, item.size, item.written, lambda: self.read(path, work))

    def digest(self, item: Item, on: Callable[[int], None]) -> bytes:
        def work(file):
            digest = hashlib.sha1()  # the quickest one. Before anything goes, both files are compared byte by byte
            for piece in iter(lambda: file.read(checks.PIECE), b""):
                digest.update(piece)
                on(len(piece))
            return digest.digest()

        path = item.path
        return self.once("digest", path, item.size, item.written, lambda: self.read(path, work))

    def forget(self) -> None:
        """Only what was read in files that are still there and still the same is worth keeping, or on a drive that isn't connected."""
        there = {kept_as(item.path): (item.size, item.written) for item in self.found.items.values()}
        there.update((kept_as(path), seen) for path, seen in (*self.projects.items(), *self.unpacked.items()))
        away = tuple(kept_as(location["path"]).rstrip(os.sep) + os.sep for location in self.locations if location["id"] in self.found.missing)
        for key in [key for key in self.cache if there.get(key[1]) != key[2:] and not key[1].startswith(away)]:
            del self.cache[key]

    def split(self, groups: Iterable[List[Item]], key: Callable[[Item], Any]) -> List[List[Item]]:
        """Splits groups by something that has to be read, and leaves out what's alone then."""
        smaller = []
        for group in groups:
            by = defaultdict(list)
            for item in group:
                self.on()
                try:
                    by[key(item)].append(item)
                except OSError as error:
                    self.trouble(item, error)
            smaller += [each for each in by.values() if len(each) > 1]
        return smaller

    def trouble(self, item: Item, error: OSError) -> None:
        if not drive_fails(error) or system.MAC and not os.path.lexists(item.path):  # a Mac says the same when somebody pulls a drive out
            self.found.skipped += 1
        elif item.id not in self.found.broken:
            self.found.failing += 1
            if "broken" in self.found.looked and not self.protected(item):
                self.found.broken[item.id] = ("damaged", "The drive couldn’t read it. Copy what matters from that drive to another one soon.")

    # The lists

    def see_through(self) -> None:
        """Finds out what was last opened by something that went through everything: a virus scan, a backup, the search of a program.
        That's no use, and with one of those on a computer nothing would ever get old. What was opened without a break of five minutes
        is looked at as one. It's such a thing when it left out next to nothing of the folders that it was in, and was quicker than
        anybody listens to sounds, or went through more of them than anybody would. A song and an instrument open theirs quickly too, but not all of so many folders."""
        opened, times = defaultdict(list), defaultdict(list)
        for item in self.found.items.values():
            times[item.folder, item.kind].append(item.touched)
            if item.touched > item.made and item.id not in self.found.used:  # an evening with old songs says nothing: each opens all of its sounds at once
                opened[int(item.touched // SWEEP)].append(item)
        for each in times.values():
            each.sort()
        runs: List[List[int]] = []
        for at in sorted(at for at, some in opened.items() if len(some) >= SWEPT_FILES / 2):
            if not runs or at > runs[-1][-1] + 1:
                runs.append([])
            runs[-1].append(at)
        for run in runs:
            begin, whole = run[0] * SWEEP, range(run[0] - 1, run[-1] + 2)
            some = [item for at in whole for item in opened.get(at, ()) if item.made < begin]
            parts, few = {(item.folder, item.kind) for item in some}, len(some) / 4
            kinds = {kind for _, kind in parts}

            def left_out(parts: Iterable[tuple]) -> int:
                return sum(bisect_left(times[part], begin - HOUR) for part in parts)  # the list of a folder can be an hour behind

            if len(some) < SWEPT_FILES or left_out(parts) > few:
                continue
            everything = left_out(part for part in times if part[1] in kinds) <= few
            quick = len(some) >= 3 * len({item.touched // 2 for item in some})  # three within two seconds, which is as exact as some drives are
            if (quick or len(some) >= (5 if everything else 50) * SWEPT_FILES) and (everything or len({folder for folder, _ in parts}) >= SWEPT_FOLDERS):
                self.sweeps.update(whole)
                for item in some:
                    item.swept = True

    def find_copies(self) -> None:
        found, by_size = self.found, defaultdict(list)
        for item in found.items.values():
            if item.size and item.kind != "leftover":
                by_size[item.size].append(item)
        groups = [group for group in by_size.values() if len(group) > 1]
        total, done = sum(map(len, groups)), 0

        def glance(item: Item) -> bytes:
            nonlocal done
            self.tell("glancing", done, total)
            done += 1
            return self.glance(item)

        groups = self.split(groups, glance)
        total, done = sum(item.size for group in groups for item in group), 0
        self.tell("comparing", 0, total)

        def on(more: int) -> None:
            nonlocal done
            done += more
            self.on()
            self.tell("comparing", done, total)

        def digest(item: Item) -> bytes:
            nonlocal done
            after = done + item.size
            found = self.digest(item, on)
            done = after  # also when it was read before
            return found

        same = []
        for group in self.split(groups, digest):
            alone, nodes = [], set()
            for item in group:  # two names of one and the same file aren't copies: taking one away frees nothing
                try:
                    node = node_of(item.path)
                except OSError:
                    continue
                if is_alias(item.path):
                    continue
                if node not in nodes:
                    nodes.add(node)
                    alone.append(item)
            if len(alone) > 1:
                same.append(alone)
        for group in same:
            copies = [item.id for item in sorted(group, key=self.rank)]
            found.groups[copies[0]] = Group(copies[0], copies, group[0].size, copies[0])
            found.group_of.update((copy, copies[0]) for copy in copies)

    def rank(self, item: Item) -> tuple:
        """How good a place for a copy is, the best one first. It's mostly up to the folder: of two with the same files one stays
        whole. What a project uses is no reason to take the same sound out of a better place: both stay then, see Cleaner._picks. But of
        two folders of the page it's the one that more songs play from: the other one can be on a USB stick. What's in the folder of a
        single song goes one day with it."""
        folder = item.folder[1]
        return (not self.protected(item), bool(COLLECTED.search(item.place)), passing(item) is not None, bool(BACKUP.search(item.path)), any(map(SPARE.search, folder.split("/"))),
                item.folder in self.with_songs, -self.lived_in[item.location], folder.count("/"), len(folder), folder, bool(SPARE.search(stem(item.name))), item.written, len(item.name), item.name)

    def is_with_its_song(self, item: Item, song: str) -> bool:
        """Reaper, Cubase and others copy a sound to the song that plays it, into a folder that's called like the song. Many also have a whole
        library beside all of their songs, which isn't meant."""
        place, song = item.folder[1], song.casefold()
        return any(folder and song.startswith(folder.rpartition("/")[2].casefold()) and (item.location, folder) in self.songs for folder in (place, *above(place)))

    def find_packed(self) -> None:
        """ZIPs whose files all lie unpacked in the folders of the page too. The biggest one that dawqol knows leads there."""
        zips = [item for item in self.found.items.values() if item.kind == "pack" and checks.ending(item.name) == "zip" and not self.protected(item)]
        named, waiting = defaultdict(list), []
        for item in self.found.items.values() if zips else ():
            named[item.size, alike(item.name)].append(item)
        for at, item in enumerate(zips):
            self.on()
            self.tell("glancing", at, len(zips))
            try:
                files = self.read(item.path, packs.inside)
            except Exception:  # it's damaged, or not a ZIP at all
                continue
            size, names = max(((each.size, each.names) for each in files if each.size and KIND_OF.get(checks.ending(each.names[0]))), default=(0, ()))
            twins = sorted((twin for name in names for twin in named.get((size, alike(name.rpartition("/")[2])), ())), key=self.rank)
            if twins:
                waiting.append((item, files, {packs.where(name, twin.top, twin.place): twin for twin in twins for name in names}))
        total, done = sum(each.size for _, files, _ in waiting for each in files), 0

        def on(more: int) -> None:
            nonlocal done
            done += more
            self.on()
            self.tell("comparing", min(done, total), total)

        def same(path: str, each: packs.Inside) -> bool:
            nonlocal done
            after = done + each.size
            try:
                written = os.stat(path).st_mtime_ns
                self.unpacked[path] = each.size, written
                return self.once("checksum", path, each.size, written, lambda: packs.checksum(path, on)) == each.crc
            except OSError:
                return False
            finally:
                done = after  # also when it was read before

        for item, files, places in waiting:
            for at, twin in places.items():
                self.on()
                there = packs.paths(files, at)
                if there and all(map(same, there, files)):
                    kept = BACKUP.search(item.path) or BACKUP.search(twin.path)  # then it's there on purpose
                    self.found.packed[item.id] = Packed(at, (twin.location, at.folder(there)), not kept and (passing(item) is not None or os.path.basename(os.path.dirname(item.path)).lower() in PASSING))
                    break

    def find_broken(self) -> None:
        items = list(self.found.items.values())
        total, done = sum(item.size for item in items), 0
        for item in items:
            self.on()
            self.tell("checking", done, total)
            done += item.size
            wait = OLD_DOWNLOAD if checks.ending(item.name) in checks.UNFINISHED | checks.PAUSED else STILL_BUSY
            if item.written / 1e9 > self.now - wait or self.protected(item):
                continue
            verdict = self.verdict(item)
            if verdict:
                self.found.broken[item.id] = verdict

    def verdict(self, item: Item) -> checks.Verdict:
        path = item.path
        try:
            if checks.ending(item.name) in ("als", "adg") and key_of("uses", path, item.size, item.written) in self.cache and self.read(path, lambda file: file.read(2)) == b"\x1f\x8b":
                return None  # it was unpacked to its end already, which only works when it's whole
            found, _ = self.once("check", path, item.size, item.written, lambda: (self.read(path, lambda file: checks.check(file, item.name, item.size, self.on)), int(self.now)))
            if found:
                seen = os.stat(path)  # the list of a folder can be behind, and a recording may go on
                if (seen.st_size, seen.st_mtime_ns) != (item.size, item.written) or checks.is_written(path) or is_alias(path):
                    return None
            return found
        except Stopped:
            raise
        except OSError as error:
            self.trouble(item, error)
        except Exception:  # odd, which isn't the same as broken
            log.exception("A file couldn't be checked")
            self.found.skipped += 1
        return None

    def find_old(self) -> None:
        before = self.now - self.found.days * DAY
        for item in sorted(self.found.items.values(), key=lambda each: each.last):
            if item.last >= before:
                break
            self.on()
            if item.kind == "leftover" or item.id in self.found.used or self.protected(item):
                continue
            try:
                seen = os.stat(item.path)
                touched = last_use(seen)  # the list of a folder can be an hour behind
            except OSError:
                continue
            if touched < before or item.swept and int(touched // SWEEP) in self.sweeps:
                if system.MAC:  # which is only asked about what looks old: it's one more look at the drive for each
                    noted = noted_use(item.path, seen)
                    if noted >= before or is_alias(item.path):
                        continue
                    item.made, touched = max(item.made, noted), max(touched, noted)
                item.touched = touched
                self.found.old[item.id] = None

    def find_songs(self) -> None:
        """A ZIP with a project in it is somebody's song, not a pack."""
        for item in self.found.items.values():
            if item.kind != "pack" or checks.ending(item.name) != "zip":
                continue
            self.on()
            try:
                song = self.once("song", item.path, item.size, item.written, lambda: self.read(item.path, checks.holds_a_song))
            except Exception:  # it's damaged, or not a ZIP at all
                continue
            if song:
                kinds = self.found.filled[item.folder]
                kinds["pack"], kinds["project"], item.kind = kinds["pack"] - 1, kinds["project"] + 1, "project"

    def is_own(self, item: Item) -> bool:
        """Whether somebody made it themselves: then it's nowhere else. Only names and places can tell."""
        if item.kind not in ("audio", "midi"):
            return False
        name, (location, folder) = stem(item.name), item.folder
        if OWN_PLACE.search(f"{os.path.basename(item.top)}/{item.place}") or OWN_NAME.search(name) or alike(name) in self.titles or (item.folder in self.songs or item.folder in self.sealed) and passing(item) is None:
            return True
        starts = {alike(name[:each.start()]) for each in re.finditer(r"[ _(-]", name)}  # "dark 140 master" and "Nightfall_Drums". But "kick 01" isn't from the song "kick"
        around, _, last = folder.rpartition("/")
        return any(len(start) > 7 or " " in start for start in starts & self.titles) or last.lower() in OWN_BESIDE and ((location, around) in self.songs or (location, around) in self.sealed)


def ends_alike(one: List[str], other: List[str]) -> bool:
    """Whether two ways to write a path can mean the same file: "samples/kick.wav" and "c:/song project/samples/kick.wav"."""
    count = min(len(one), len(other))
    return one[-count:] == other[-count:]


def closest(parts: List[str], items: List[Item]) -> List[Item]:
    """Of files with the right name the ones that are in folders with the right names too, as far as that goes. Otherwise all. One folder
    says nothing when there were more: half of all packs have one that's called "Kicks"."""
    def common(path: str) -> int:
        count = 0
        for one, other in zip(reversed(parts), reversed(path.split(os.sep))):
            if one != alike(other):
                break
            count += 1
        return count

    counts = [max(common(item.path), common(item.path.replace(":", os.sep)) if system.MAC and ":" in item.name else 0) for item in items]  # the second one: as Finder says it
    best = max(counts)
    return [item for item, count in zip(items, counts) if count == best] if best > 2 or best >= len(parts) - 1 else items


def plain(name: str) -> str:
    """"Pack (1)" and "Copy of Pack" are "pack"."""
    return alike(SPARE.sub("", name))


def stem(name: str) -> str:
    return os.path.splitext(name)[0]


def beside(names: Iterable[str]) -> Set[str]:
    """What's in a folder with some of Live's notes, with and without endings."""
    return {each for name in map(system.key, map(real_name, names)) if not name.endswith(".asd") for each in (name, stem(name))}


def is_left(name: str, sounds: Set[str]) -> bool:
    """Whether Live's notes about a sound ("kick.wav.asd") are all that's left of it."""
    return system.key(name[:-4]) not in sounds


def above(place: str) -> Iterable[str]:
    """The folders that something is in, from the closest one to the whole location ("")."""
    while place:
        place = place.rpartition("/")[0]
        yield place


def passing(item: Item, places: Iterable[str] = PASSING) -> Optional[str]:
    """For a file that's somewhere nobody keeps things on purpose: what came there, which is a folder ("" is the whole location) or
    only the file itself. None when it's in a better place, like a folder on the Desktop that somebody picked."""
    parts = [*item.top.split(os.sep), *item.place.split("/")]
    first = len(parts) - item.place.count("/") - 1  # of the ones inside the location
    for at, part in enumerate(parts[:-1]):
        if part.lower() in places and (at >= first or part.lower() == "downloads"):
            return "/".join(parts[first:at + 2])
    return None


def spare(item: Item, stays: Item) -> Optional[str]:
    """For a copy that nobody would miss: what has to be elsewhere as a whole for that, the folder that it came in or only the file
    itself. None: only its owner can tell. Ten kits with the same kick are ten whole kits, a copy on another drive or in a
    backup is there on purpose, two stems that sound the same have two names for a reason, and a kit whose sounds have names of
    their own is one that somebody put together. Many keep all of their sounds on the Desktop."""
    if BACKUP.search(item.path) or BACKUP.search(stays.path):
        return None
    called_alike = plain(stem(item.name)) == plain(stem(stays.name))
    if item.folder == stays.folder:
        return item.place if called_alike else None
    came = passing(item, PASSING - {"desktop"})
    if came is not None and passing(stays) is None:
        return came if called_alike else None
    one, other = item.folder[1].split("/"), stays.folder[1].split("/")
    while len(one) > 1 and len(other) > 1 and alike(one[-1]) == alike(other[-1]):  # "Kicks" in "Pack" and in "Pack (1)"
        one.pop()
        # "Pack (1)/Pack", as Windows unpacks it, beside "Pack". Not beside the same one on another drive
        if SPARE.search(one[-1]) and plain(one[-1]) == plain(other[-1]) and alike(one[-1]) not in map(alike, other[-2:]):
            break
        other.pop()
    return "/".join(one) if SPARE.search(one[-1]) and not SPARE.search(other[-1]) and plain(one[-1]) == plain(other[-1]) else None
