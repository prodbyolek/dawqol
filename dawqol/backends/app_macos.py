"""What an app in a Mac's menu bar needs that a program in Windows' tray doesn't."""

from __future__ import annotations

import logging
import os
import time
from typing import Callable

import psutil

from AppKit import NSAppearance, NSApplication, NSTerminateNow
from objc import super  # PyObjC's own. Python's doesn't find a method of macOS's that nobody has asked for yet
from Foundation import NSActivityUserInitiatedAllowingIdleSystemSleep, NSAppleEventManager, NSObject, NSProcessInfo

log = logging.getLogger(__name__)


def _number(four: bytes) -> int:
    return int.from_bytes(four, "big")


NOT_TO_THE_FRONT = "QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"
START, FROM, AT_LOGIN = _number(b"oapp"), _number(b"prdt"), _number(b"lgit")  # kAEOpenApplication, keyAEPropData, keyAELaunchedAsLogInItem
RESTORED = _number(b"rsto")  # macOS opened it again after a restart, for "Reopen windows when logging back in"


class Told(NSObject):
    """macOS tells this one what people do with the app. It has to be there before Qt's own application: Qt keeps it then and passes
    everything on, but one that comes later takes the place of Qt's, and nothing in the menu can be clicked any more."""

    def init(self):
        self = super().init()
        self.at_login = False  # macOS started the app, not the person
        self.launched = False  # macOS has said how it started the app
        self.on_open: Callable[[], None] = lambda: None
        self.on_quit: Callable[[], None] = lambda: None
        return self

    def applicationDidFinishLaunching_(self, _notification) -> None:
        event = NSAppleEventManager.sharedAppleEventManager().currentAppleEvent()  # only here it still says how the app was started
        if event is not None and event.eventID() == START:
            why = event.paramDescriptorForKeyword_(FROM)
            self.at_login = why is not None and why.enumCodeValue() in (AT_LOGIN, RESTORED)
        self.launched = True

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible) -> bool:
        """Somebody opened the app again, in Finder or with Spotlight. That starts no second one, as it does on Windows."""
        try:
            self.on_open()
        except Exception:
            log.exception("Opening the loader again failed")
        return True


    def applicationShouldTerminate_(self, _app) -> int:
        """Somebody quits it, logs out or shuts the Mac down. Left to Qt it says no and quits a moment later, and when that takes longer,
        macOS tells people that dawqol keeps them from logging out."""
        try:
            self.on_quit()
        except Exception:
            log.exception("The loader didn't quit as it should")
        return NSTerminateNow


def begin() -> Told:
    """Before Qt's application. Keep what comes back, macOS doesn't."""
    os.environ[NOT_TO_THE_FRONT] = "1"  # else Qt takes the keyboard away from the DAW at every start
    told = Told.alloc().init()
    NSApplication.sharedApplication().setDelegate_(told)
    NSApplication.sharedApplication().disableRelaunchOnLogin()  # "Reopen windows when logging back in" would start it like somebody, browser and all. The login item starts it
    return told


def begun() -> None:
    """Once Qt has looked at it, when the app runs. What we open for somebody gets our settings, and another program with Qt should come to the front."""
    os.environ.pop(NOT_TO_THE_FRONT, None)


def just_logged_in(seconds: float = 120) -> bool:
    """Whether this person logged in to the Mac a moment ago. Not every macOS says that it opened the app for that (Told.at_login)."""
    me, now = os.getuid(), time.time()
    for process in psutil.process_iter(["name", "uids", "create_time"]):
        try:
            if process.info["name"] == "loginwindow" and process.info["uids"].real == me:
                return now - process.info["create_time"] < seconds
        except (psutil.Error, AttributeError, TypeError):
            continue
    return False


def stay_awake():
    """macOS slows down apps without a window, and then shortcuts come late. The Mac itself may still go to sleep. Keep what comes back."""
    return NSProcessInfo.processInfo().beginActivityWithOptions_reason_(NSActivityUserInitiatedAllowingIdleSystemSleep, "Watching the DAW and its shortcuts")


def come_forward() -> None:
    """Right before a window that somebody asked for, on the page or in the menu: an app in the menu bar is never the one in front."""
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)


def dark(window_id: int) -> None:
    """A dark bar above one window. Asking Qt for that would also colour the icon in the menu bar."""
    import objc

    view = objc.objc_object(c_void_p=window_id)
    view.window().setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))
