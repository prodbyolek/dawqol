"""What dawqol asks macOS about other programs, and the only place where it does: which DAWs are open, where their windows are,
what accessibility says about them, and their keys.

Accessibility only answers once somebody has allowed it in the Mac's Privacy & Security (see allowed()). Without that nothing here fails,
there's just less to see.

Everything can be called from any thread, except for characters(). Places are counted from the main screen's top left corner, everywhere.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import plistlib
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

import HIServices
import objc
from objc import super  # PyObjC's own. Python's doesn't find a method of macOS's that nobody has asked for yet
from AppKit import NSApplication, NSApplicationActivateIgnoringOtherApps, NSModalResponseOK, NSOpenPanel, NSRunningApplication, NSWorkspace
from Foundation import NSURL, NSArray, NSDistributedNotificationCenter, NSNotificationSuspensionBehaviorDeliverImmediately, NSObject, NSOperationQueue
from CoreFoundation import (
    CFEqual,
    CFMachPortCreateRunLoopSource,
    CFMachPortInvalidate,
    CFRunLoopAddSource,
    CFRunLoopGetCurrent,
    CFRunLoopRemoveSource,
    CFRunLoopRunInMode,
    kCFRunLoopDefaultMode,
)
from HIServices import (
    AXIsProcessTrustedWithOptions,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementCreateSystemWide,
    AXUIElementGetPid,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
    AXValueGetValue,
    kAXErrorAPIDisabled,
    kAXErrorCannotComplete,
    kAXValueCGPointType,
    kAXValueCGSizeType,
)
from Quartz import (
    CGEventCreate,
    CGEventCreateKeyboardEvent,
    CGEventGetFlags,
    CGEventGetIntegerValueField,
    CGEventGetLocation,
    CGEventPostToPid,
    CGEventSetFlags,
    CGEventSetIntegerValueField,
    CGEventSourceCreate,
    CGEventSourceKeyState,
    CGEventSourceSetLocalEventsFilterDuringSuppressionState,
    CGEventSourceSetLocalEventsSuppressionInterval,
    CGEventTapCreate,
    CGEventTapEnable,
    CGPreflightPostEventAccess,
    CGWindowListCopyWindowInfo,
    kCGEventFlagsChanged,
    kCGEventKeyDown,
    kCGEventKeyUp,
    kCGEventSourceStateHIDSystemState,
    kCGEventSourceStatePrivate,
    kCGEventSourceUserData,
    kCGEventSuppressionStateRemoteMouseDrag,
    kCGEventSuppressionStateSuppressionInterval,
    kCGEventTapDisabledByTimeout,
    kCGEventTapDisabledByUserInput,
    kCGEventTapOptionDefault,
    kCGHeadInsertEventTap,
    kCGKeyboardEventAutorepeat,
    kCGKeyboardEventKeycode,
    kCGNullWindowID,
    kCGSessionEventTap,
    kCGWindowListExcludeDesktopElements,
    kCGWindowListOptionOnScreenOnly,
)

log = logging.getLogger(__name__)

Box = Tuple[float, float, float, float]  # left, top, width, height
Element = Any  # something in another program's window, for ask(), press() and put()

ANSWER_SECONDS = 1.0  # how long a program may take for one answer. macOS would wait for six
OURS = 0x6461_7771  # marks the keys that we press ourselves
REAL = 0x100  # every key that somebody presses says so, and some programs look
DOWN, UP, MODIFIER = kCGEventKeyDown, kCGEventKeyUp, kCGEventFlagsChanged
ALLOWED_FLAG = "--allowed"  # for a process of ours that only says what allowed() does
SETTINGS = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"  # the page in System Settings, whatever it's called there


class NoAnswer(OSError):
    """The program is too busy to answer, like a DAW that opens a project. Or nobody allowed us to ask it."""


def _tidy(function):
    """What macOS makes for an answer goes away right after it. Only the main thread has somebody who does that."""
    @functools.wraps(function)
    def call(*arguments, **more):
        with objc.autorelease_pool():
            return function(*arguments, **more)
    return call


# ---------- Programs and where their windows are: nobody has to allow that ----------

@_tidy
def open_apps(*bundles: str) -> List[Tuple[int, str]]:
    """The process and the program file of every open app with one of these identifiers. People rename apps, but those stay."""
    found = []
    for bundle in bundles:
        for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle) or ():
            file = app.executableURL()
            if file is not None and not app.isTerminated():
                found.append((int(app.processIdentifier()), str(file.path())))
    return found


@_tidy
def installed(bundle: str) -> List[str]:
    """Every copy of an app on this Mac that macOS knows of, but not the ones in the Trash or on another disk, like the one that it came on."""
    paths = [str(url.path()) for url in NSWorkspace.sharedWorkspace().URLsForApplicationsWithBundleIdentifier_(bundle) or ()]
    return [path for path in paths if not path.startswith("/Volumes/") and "/.Trash/" not in path]


@_tidy
def front() -> int:
    """The process of the app in front, or 0."""
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


@_tidy
def come_to_front(pid: int) -> None:
    """Puts an app in front of all others. macOS mostly keeps one app from doing that with another one, except through accessibility. Asked
    by a program that isn't in front itself, macOS 14 and newer mostly say yes and do nothing. Opening the app's bundle works then."""
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is None or may_ask(str(app.bundleIdentifier() or "")) and put(program(pid), "AXFrontmost", True):
        return
    before = front()
    app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
    until = time.monotonic() + 0.5
    while front() != pid and time.monotonic() < until:
        time.sleep(0.05)
    bundle = app.bundleURL()
    # Only while the app from before is still in front: else somebody clicked elsewhere meanwhile. Not a closed one, open would start it again
    if front() == before != pid and bundle is not None and not app.isTerminated() and pid != os.getpid():
        subprocess.Popen(["/usr/bin/open", str(bundle.path())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def give_back(pid: int) -> None:
    """Hands the front back to the app that had it, if dawqol still has it. macOS goes on calling a program in the menu bar the app in front
    after its window has closed, until somebody clicks elsewhere. Main thread."""
    if not pid or pid == os.getpid() or front() != os.getpid():
        return
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is None or app.isTerminated():
        return
    ours = NSApplication.sharedApplication()
    if hasattr(ours, "yieldActivationToApplication_"):  # macOS 14 and newer: the app in front hands it over, nobody takes it
        ours.yieldActivationToApplication_(app)
    app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)


@_tidy
def on_screen(pids: Iterable[int]) -> List[Tuple[int, int, Box, str]]:
    """These programs' windows that can be seen, front to back: process, layer, place and name. Usual ones are on layer 0, and what floats
    above them is on a higher one. The name is mostly empty: macOS keeps it for who may record the screen, and we don't ask anyone for that."""
    found, wanted = [], frozenset(pids)
    for window in CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID) or ():
        pid = int(window["kCGWindowOwnerPID"])
        if pid in wanted and window.get("kCGWindowAlpha", 1) > 0:
            place = window["kCGWindowBounds"]
            found.append((pid, int(window["kCGWindowLayer"]), tuple(float(place[side]) for side in ("X", "Y", "Width", "Height")),
                          str(window.get("kCGWindowName") or "")))
    return found


@_tidy
def pointer() -> Tuple[float, float]:
    place = CGEventGetLocation(CGEventCreate(None))
    return float(place[0]), float(place[1])


def when_awake(tell: Callable[[], None]) -> List[Any]:
    """Calls it on the main thread when the Mac wakes up, or when this person is back after another one used it. Keep what comes back."""
    center = NSWorkspace.sharedWorkspace().notificationCenter()
    return [center.addObserverForName_object_queue_usingBlock_(name, None, NSOperationQueue.mainQueue(), lambda _notification: tell())
            for name in ("NSWorkspaceDidWakeNotification", "NSWorkspaceScreensDidWakeNotification", "NSWorkspaceSessionDidBecomeActiveNotification")]


def pick_folder(start: str, message: str, button: str) -> bool:
    """Has somebody choose a folder, also one inside of an app, and waits until they have. Says whether they did. macOS lets us into what
    somebody picks there, even where it lets nobody in otherwise. Never call this on the main thread, that's where the window is."""
    answered, chosen, before = threading.Event(), [], front()

    def finish(answer) -> None:
        chosen.append(answer == NSModalResponseOK)
        try:
            give_back(before)  # Live, say, which gets its theme now, or the browser
        except Exception:
            log.exception("The app from before can't come to the front again")
        answered.set()

    def show() -> None:
        try:
            panel = NSOpenPanel.openPanel()
            panel.setTreatsFilePackagesAsDirectories_(True)
            panel.setCanChooseDirectories_(True)  # macOS 27 wants these two after that one
            panel.setCanChooseFiles_(False)
            panel.setDirectoryURL_(NSURL.fileURLWithPath_(start))
            panel.setMessage_(message)
            panel.setPrompt_(button)
            panel.setFloatingPanel_(True)
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            panel.beginWithCompletionHandler_(finish)
        except Exception:
            log.exception("The window for choosing a folder can't be opened")
            answered.set()

    NSOperationQueue.mainQueue().addOperationWithBlock_(show)
    answered.wait()
    until = time.monotonic() + 1  # whoever asked looks at the app in front right after this
    while before and before != os.getpid() and front() == os.getpid() and time.monotonic() < until:
        time.sleep(0.05)
    return any(chosen)


# ---------- Accessibility ----------

_one_at_a_time = threading.RLock()  # nobody promises that two threads may ask at once
AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), ANSWER_SECONDS)


# macOS before 27.3 doesn't mind the first one, and PyObjC only has its name on a Mac that knows it
TARGET = getattr(HIServices, "kAXTrustedCheckOptionTargetBundleIdentifier", "AXTrustedCheckOptionTargetBundleIdentifier")
EVERY_APP = getattr(HIServices, "kAXTrustedCheckTargetAllApplications", "*")
PROMPT = getattr(HIServices, "kAXTrustedCheckOptionPrompt", "AXTrustedCheckOptionPrompt")


@_tidy
def allowed() -> str:
    """What somebody allowed us: "all", or "some" (to see single apps and use their controls, but no keys: macOS has that since 27.3), or ""."""
    if not AXIsProcessTrustedWithOptions(None):
        return ""
    return "all" if AXIsProcessTrustedWithOptions({TARGET: EVERY_APP}) or CGPreflightPostEventAccess() else "some"


def allowed_afresh() -> str:
    """The same, asked by another process of ours. macOS sometimes goes on telling a program what was right before. "unknown" when that failed."""
    try:
        done = subprocess.run([sys.executable, ALLOWED_FLAG], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=10, check=True)
        return done.stdout.decode().strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"


class Changes:
    """Hears when somebody changed what any app on this Mac may do. macOS says that right away, when allowed() may not know it yet."""

    def __init__(self):
        self._system, self._number = ctypes.CDLL(None), ctypes.c_int(-1)
        self._system.notify_register_check(b"com.apple.tcc.access.changed", ctypes.byref(self._number))
        self.any()  # the first answer is always yes

    def any(self) -> bool:
        """Since the last time that somebody asked this one here. That costs next to nothing."""
        changed = ctypes.c_int()
        return not self._system.notify_check(self._number, ctypes.byref(changed)) and bool(changed.value)


@_tidy
def may_ask(bundle: str) -> bool:
    """Whether this app is one that we may see. Nobody should ask() it before: it wouldn't answer any more then, until we're started again."""
    return allowed() == "all" or bool(AXIsProcessTrustedWithOptions({TARGET: bundle}))


@_tidy
def ask_to_allow(bundle: str = "") -> None:
    """Puts us on the list in System Settings. Up to 27.2 macOS also shows a question, but only the first time. With an app, macOS asks
    whether we may see that one now, if somebody has chosen to be asked."""
    AXIsProcessTrustedWithOptions({PROMPT: True, **({TARGET: bundle} if bundle else {})})


@_tidy
def program(pid: int) -> Element:
    return AXUIElementCreateApplication(pid)


@_tidy
def ask(element: Element, what: str) -> Any:
    """One thing that it says about itself, like "AXTitle". None when it doesn't have that, or isn't there any more. Raises NoAnswer."""
    with _one_at_a_time:
        error, value = AXUIElementCopyAttributeValue(element, what, None)
    if error in (kAXErrorCannotComplete, kAXErrorAPIDisabled):
        raise NoAnswer(what)
    if error:
        return None
    return list(value) if isinstance(value, NSArray) else value  # going through it later would leave a little behind that nobody frees


@_tidy
def place(element: Element) -> Optional[Box]:
    """Where it is. Raises NoAnswer."""
    corner, size = ask(element, "AXPosition"), ask(element, "AXSize")
    if corner is None or size is None:
        return None
    (_, corner), (_, size) = AXValueGetValue(corner, kAXValueCGPointType, None), AXValueGetValue(size, kAXValueCGSizeType, None)
    return float(corner[0]), float(corner[1]), float(size[0]), float(size[1])


@_tidy
def press(element: Element, action: str = "AXPress") -> bool:
    """Whether its program says that it worked. That can be wrong: when it opens something, it can be too busy to say so."""
    with _one_at_a_time:
        return AXUIElementPerformAction(element, action) == 0


@_tidy
def put(element: Element, what: str, value: Any) -> bool:
    with _one_at_a_time:
        return AXUIElementSetAttributeValue(element, what, value) == 0


@_tidy
def has_keyboard() -> int:
    """The process that gets what somebody types, or 0 when nobody says. Not always the one in front: Spotlight opens above that."""
    try:
        app = ask(AXUIElementCreateSystemWide(), "AXFocusedApplication")
    except NoAnswer:
        return 0
    error, pid = AXUIElementGetPid(app, None) if app is not None else (1, 0)
    return 0 if error else int(pid)


@_tidy
def same(one: Element, other: Element) -> bool:
    return one is not None and other is not None and bool(CFEqual(one, other))


# ---------- Keys ----------

class Tap:
    """Has a look at every key before any program gets it. Belongs to the thread that made it, and only works during turn(): until then
    all keys of this Mac wait. So whoever has one does nothing else that takes time.

    look(kind, key code, modifiers, whether the keyboard repeats it): True keeps the key from everyone. kind is DOWN, UP or MODIFIER."""

    def __init__(self, look: Callable[[int, int, int, bool], bool]):
        """Raises OSError when macOS doesn't let us."""
        self._look = look
        # Until macOS says that it stopped it: we were too slow, or nobody allows it any more. Don't ask macOS whether it's on: every answer
        # costs a bit of memory that never comes back, and asking all the time has stopped whole Macs.
        self.works = True
        self.slowest = 0.0  # seconds that a key had to wait for us. macOS gives up on us after about one
        kinds = 1 << DOWN | 1 << UP | 1 << MODIFIER
        self._port = CGEventTapCreate(kCGSessionEventTap, kCGHeadInsertEventTap, kCGEventTapOptionDefault, kinds, self._on_key, None)
        if self._port is None:
            raise OSError("macOS doesn't let us look at keys")
        self._source, self._loop = CFMachPortCreateRunLoopSource(None, self._port, 0), CFRunLoopGetCurrent()
        CFRunLoopAddSource(self._loop, self._source, kCFRunLoopDefaultMode)
        CGEventTapEnable(self._port, True)

    def _on_key(self, _proxy, kind, event, _about):
        """None keeps the event from everyone. What goes wrong in here would end the program."""
        try:
            if kind in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                self.works = False  # never start it again from here: when nobody allows it, that stops the whole keyboard
            elif CGEventGetIntegerValueField(event, kCGEventSourceUserData) != OURS:
                started = time.monotonic()
                taken = self._look(kind, CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode), CGEventGetFlags(event),
                                   bool(CGEventGetIntegerValueField(event, kCGKeyboardEventAutorepeat)))
                self.slowest = max(self.slowest, time.monotonic() - started)
                if taken:
                    return None
        except Exception:
            log.exception("A key could not be handled")
        return event

    @_tidy
    def turn(self, seconds: float) -> None:
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, seconds, False)

    @_tidy
    def close(self) -> None:
        CGEventTapEnable(self._port, False)
        CFRunLoopRemoveSource(self._loop, self._source, kCFRunLoopDefaultMode)
        CFMachPortInvalidate(self._port)


@functools.lru_cache(maxsize=None)
def _hands():
    source = CGEventSourceCreate(kCGEventSourceStatePrivate)  # what's held on the real keyboard doesn't mix with ours
    CGEventSourceSetLocalEventsSuppressionInterval(source, 0.0)  # else macOS holds back the real keyboard for a moment after our keys
    for state in (kCGEventSuppressionStateSuppressionInterval, kCGEventSuppressionStateRemoteMouseDrag):
        CGEventSourceSetLocalEventsFilterDuringSuppressionState(source, 0b111, state)
    return source


@_tidy
def send(pid: int, code: int, down: bool, modifiers: int) -> None:
    """Presses or releases a key for one program. Nobody else gets it, not even macOS, which has uses of its own for keys like Command and
    Space. modifiers: what's held with it, as in Tap's look()."""
    event = CGEventCreateKeyboardEvent(_hands(), code, down)
    CGEventSetFlags(event, modifiers | REAL)
    CGEventSetIntegerValueField(event, kCGEventSourceUserData, OURS)
    CGEventPostToPid(pid, event)


def is_down(code: int) -> bool:
    return bool(CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, code))


# ---------- What's on the keys ----------
# PyObjC has no names for these old functions.

@functools.lru_cache(maxsize=None)
def _carbon():
    carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
    for name in ("TISCopyCurrentKeyboardLayoutInputSource", "TISCopyCurrentASCIICapableKeyboardLayoutInputSource"):
        getattr(carbon, name).restype = ctypes.c_void_p
        getattr(carbon, name).argtypes = []
    carbon.TISGetInputSourceProperty.restype = ctypes.c_void_p
    carbon.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    carbon.LMGetKbdType.restype = ctypes.c_uint8
    carbon.LMGetKbdType.argtypes = []
    carbon.IsSecureEventInputEnabled.restype = ctypes.c_bool
    carbon.IsSecureEventInputEnabled.argtypes = []
    carbon.UCKeyTranslate.restype = ctypes.c_int32
    carbon.UCKeyTranslate.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                      ctypes.POINTER(ctypes.c_uint32), ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_uint16)]
    return carbon


@functools.lru_cache(maxsize=None)
def _core():
    core = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    core.CFDataGetBytePtr.restype = ctypes.c_void_p
    core.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    core.CFRelease.restype = None
    core.CFRelease.argtypes = [ctypes.c_void_p]
    return core


Characters = Dict[Tuple[int, FrozenSet[str]], str]
HELD = {frozenset(): 0, frozenset({"Shift"}): 2, frozenset({"Command"}): 1}  # as UCKeyTranslate counts them


def characters(latin: bool = False) -> Characters:
    """What each key types now, alone, with Shift and with Command: {(key code, what's held): character}. latin: on the last keyboard layout
    with letters from A to Z, for people who write in others. Only on the main thread: macOS ends the program anywhere else."""
    carbon, core = _carbon(), _core()
    source = getattr(carbon, "TISCopyCurrentASCIICapableKeyboardLayoutInputSource" if latin else "TISCopyCurrentKeyboardLayoutInputSource")()
    if not source:
        return {}
    try:
        data = carbon.TISGetInputSourceProperty(source, ctypes.c_void_p.in_dll(carbon, "kTISPropertyUnicodeKeyLayoutData"))
        layout = core.CFDataGetBytePtr(data) if data else None
        found: Characters = {}
        for code in range(0x7F) if layout else ():
            for held, state in HELD.items():
                dead, length, text = ctypes.c_uint32(), ctypes.c_ulong(), (ctypes.c_uint16 * 8)()
                failed = carbon.UCKeyTranslate(layout, code, 0, state, carbon.LMGetKbdType(), 1, ctypes.byref(dead), 8, ctypes.byref(length), text)
                character = "" if failed else bytes(text)[:2 * length.value].decode("utf-16-le", "ignore")
                if character.strip() and character.isprintable():
                    found[code, held] = character
        return found
    finally:
        core.CFRelease(source)


class _Hears(NSObject):
    """Hears what macOS tells all programs. Other programs' news wait while an app isn't the active one, and one that's only in the menu bar
    hardly ever is: unless it asks for them at once, and that takes one of these."""

    def initWithTell_(self, tell: Callable[[], None]):
        self = super().init()
        if self is not None:
            self.tell = tell
        return self

    @objc.typedSelector(b"v@:@")
    def heard_(self, _notification) -> None:
        NSOperationQueue.mainQueue().addOperationWithBlock_(self.tell)


def when_keyboard_changes(tell: Callable[[], None]) -> Any:
    """Calls it on the main thread when somebody changes to another keyboard layout. Keep what comes back."""
    hears = _Hears.alloc().initWithTell_(tell)
    NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_suspensionBehavior_(
        hears, "heard:", "com.apple.Carbon.TISNotifySelectedKeyboardInputSourceChanged", None, NSNotificationSuspensionBehaviorDeliverImmediately)
    return hears


def is_secret() -> bool:
    """Whether somebody is typing a password somewhere. Until that's over nobody sees any keys, and shortcuts don't work."""
    return bool(_carbon().IsSecureEventInputEnabled())


KINDS = {0x414E5349: "ansi", 0x49534F20: "iso", 0x4A495320: "jis"}  # 'ANSI', 'ISO ' and 'JIS ', as KBGetLayoutType says them


def keyboard_kind() -> str:
    """What kind of keyboard macOS says this is: "ansi", "iso" or "jis", or "" when it can't tell."""
    try:
        carbon = _carbon()
        carbon.KBGetLayoutType.restype = ctypes.c_uint32
        carbon.KBGetLayoutType.argtypes = [ctypes.c_int16]
    except AttributeError:  # a macOS without it
        return ""
    return KINDS.get(carbon.KBGetLayoutType(carbon.LMGetKbdType()), "")


def hid_devices() -> List[Dict[str, Any]]:
    """What macOS says about its keyboards, mice and the like, one dict each, with "Product", "PrimaryUsagePage", "PrimaryUsage" and
    "Built-In". [] when it can't say. It takes a moment, so never on the main thread."""
    try:
        done = subprocess.run(["/usr/sbin/ioreg", "-a", "-r", "-c", "IOHIDDevice", "-d", "1"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
        found = plistlib.loads(done.stdout)
    except Exception:
        log.exception("macOS doesn't say which keyboards there are")
        return []
    return [each for each in found if isinstance(each, dict)] if isinstance(found, list) else []


def idle_seconds() -> float:
    """How long ago somebody last used the keyboard, the mouse or the trackpad, in seconds: never which keys."""
    import Quartz

    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateCombinedSessionState, Quartz.kCGAnyInputEventType)
