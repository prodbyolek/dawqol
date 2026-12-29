"""Shortcuts on Windows: notices your keys while a DAW is in front, and presses the DAW's own keys instead.

Keys are only looked at while a DAW that has shortcuts is in front. No key is stored or sent anywhere. What it finds out about the keyboard
goes to the Shortcuts page, so that it draws the right one (hints): the layout, the names keyboards give themselves, whether there's a
battery, and whether a number-pad key or the one beside the left Shift was ever pressed, never which one.
In a text field and in plugin windows everything is left alone, so typing a name just works.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import threading
from collections import deque
from ctypes import wintypes
from typing import Callable, Dict, List, Optional, Tuple

from ..config import Config
from ..daws import DawSpec, recognise
from ..shortcuts import MODIFIERS, PLACES, Press, TELLING, combination, for_daw, for_monitor, keyboard_names, types_text
from .windows import _class, _exe, _fl_class, _focus, _parents, _title, user32

log = logging.getLogger(__name__)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

LOOK_MS = 250  # how often to check which program is in front
ASK_SECONDS = 0.15  # Windows gives up on us after 0.3
OURS = 0x6461_7771  # marks the keys we press ourselves

WM_KEYUP, WM_TIMER, WM_QUIT, WM_PRESS, WM_CONFIGURE = 0x0101, 0x0113, 0x0012, 0x8001, 0x8002
EXTENDED, INJECTED, RELEASED = 0x01, 0x10, 0x80  # in _KeyEvent.flags. INJECTED: a program pressed it
RIM_TYPEKEYBOARD, RIDI_DEVICENAME = 1, 0x20000007  # for GetRawInputDeviceList and GetRawInputDeviceInfoW
ERROR = 0xFFFFFFFF  # what those two say when they fail, as a UINT
INVALID = ctypes.c_void_p(-1).value  # INVALID_HANDLE_VALUE
ALTGR_SIGNS = "@€\\|[]{}~ł"  # signs that need AltGr on keyboards that have it
TO_SCAN, TO_CHARACTER, SCAN_TO_KEY, TO_LONG_SCAN = 0, 2, 3, 4  # for MapVirtualKeyExW
EDIT, DOCUMENT, WINDOW, PANE = 50004, 50030, 50032, 50033  # UI Automation control types
GW_OWNER = 4  # for GetWindow
NOTHING_KEY = 0xE8  # no key has this code. Pressing it stops a released Alt from opening the menu
CHARACTER = 0xE7  # a program types text directly, without saying which key
WINDOWS_KEYS = (0x5B, 0x5C)
HOLDS = {"Ctrl": (0xA2, 0xA3), "Shift": (0xA0, 0xA1), "Alt": (0xA4, 0xA5)}  # left and right
EXTENDED_KEYS = {0xA3, 0xA5}
NUMPAD = {"NumpadDecimal": 0x6E, **{f"Numpad{digit}": 0x60 + digit for digit in range(10)}}  # also without Num Lock
PLACE_OF = {scan: place for place, scan in PLACES.items()}
US_LABELS = {
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]", "Semicolon": ";", "Quote": "'",
    "Backquote": "`", "Backslash": "\\", "IntlBackslash": "\\", "Comma": ",", "Period": ".", "Slash": "/",
    **{place: place[-1] for place in PLACES if place.startswith(("Key", "Digit"))},
}


class _KeyEvent(ctypes.Structure):
    _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _KeyInput(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _MouseInput(ctypes.Structure):  # never used, but the biggest member decides the size
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _AnyInput(ctypes.Union):
    _fields_ = [("key", _KeyInput), ("mouse", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("any", _AnyInput)]


class _RawInputDevice(ctypes.Structure):
    _fields_ = [("handle", wintypes.HANDLE), ("type", wintypes.DWORD)]


class _PowerStatus(ctypes.Structure):
    _fields_ = [("ac", ctypes.c_ubyte), ("battery", ctypes.c_ubyte), ("percent", ctypes.c_ubyte), ("saver", ctypes.c_ubyte),
                ("seconds", wintypes.DWORD), ("full_seconds", wintypes.DWORD)]


HookProc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HookProc, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.GetKeyboardLayout.restype = wintypes.HKL
user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.HKL]
user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, wintypes.HKL]
user32.VkKeyScanExW.restype = ctypes.c_short
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
user32.GetKeyboardType.argtypes = [ctypes.c_int]
user32.GetKeyboardType.restype = ctypes.c_int
user32.GetRawInputDeviceList.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.UINT), wintypes.UINT]
user32.GetRawInputDeviceList.restype = wintypes.UINT
user32.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p, ctypes.POINTER(wintypes.UINT)]
user32.GetRawInputDeviceInfoW.restype = wintypes.UINT
kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(_PowerStatus)]
kernel32.GetSystemPowerStatus.restype = wintypes.BOOL
try:
    hid = ctypes.WinDLL("hid", use_last_error=True)
    hid.HidD_GetProductString.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
    hid.HidD_GetProductString.restype = wintypes.BOOLEAN
except OSError:  # a Windows without it, like some servers
    hid = None


class ShortcutKeys:
    """Everything happens on its own thread. on_change runs there too (and once on the "keyboards" thread), and so does on_action: one of Audio Monitor's keys was pressed
    ("monitor-show", say), which presses nothing in the DAW."""

    def __init__(self, on_change: Callable[[], None] = lambda: None, on_action: Callable[[str], None] = lambda does: None):
        self.on_change, self.on_action = on_change, on_action
        self.labels: Dict[str, str] = {}  # what's printed on the keys, where it differs from a US keyboard
        self.blocked = False  # the DAW runs as administrator, so Windows keeps its keys from us
        self._config: Optional[Config] = None
        self._window = None  # the window in front when we last looked
        self._live = False
        self._presses: Dict[str, Press] = {}
        self._held: Dict[str, Optional[Press]] = {}  # keys that are down. None: that press went to the DAW
        self._waiting: deque = deque()
        self._hook = None
        self._on_key_pointer = HookProc(self._on_key)  # must outlive the hook
        self._typing = _TypingCheck()
        self._thread_id = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="keys", daemon=True)
        self._layout: Tuple[str, str, Optional[bool]] = ("", "", None)  # what the layout says, see _layout_hints()
        self._keyboards: Tuple[List[str], Optional[bool]] = ([], None)  # their names, and whether there's a battery
        self._seen = {"pad": False, "iso": False}  # see TELLING
        self._looking = threading.Thread(target=self._look_at_keyboards, name="keyboards", daemon=True)

    # Called from other threads

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()
        self._looking.start()

    def stop(self) -> None:
        self._post(WM_QUIT)
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def configure(self, config: Optional[Config]) -> None:
        """No config means rest."""
        self._config = config
        self._post(WM_CONFIGURE)

    @property
    def hints(self) -> dict:
        """What the Shortcuts page may know about this keyboard, so that it draws the right one (api/keyboards.py checks it): never a key."""
        (layout, shape, altgr), (names, laptop) = self._layout, self._keyboards
        return {"layout": layout, "shape": shape, "altgr": altgr, "laptop": laptop, "names": list(names), "seen": dict(self._seen)}

    def _post(self, message: int) -> None:
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, message, 0, 0)

    # Our own thread

    def _run(self) -> None:
        message = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)  # from here on others can post to us
        self._thread_id = kernel32.GetCurrentThreadId()
        layout = user32.GetKeyboardLayout(0)
        self.labels, self._layout = _labels(layout), _layout_hints(layout)
        self._ready.set()
        user32.SetTimer(None, 0, LOOK_MS, None)
        try:
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                try:
                    if message.message == WM_PRESS and self._waiting:
                        self._send(self._waiting.popleft())
                    elif message.message in (WM_TIMER, WM_CONFIGURE):
                        self._look(again=message.message == WM_CONFIGURE)
                except Exception:
                    log.exception("Shortcuts failed, will keep trying")
        finally:
            self._listen(False)

    def _look(self, again: bool = False) -> None:
        """Listen while the window in front belongs to a DAW that has shortcuts."""
        window = user32.GetForegroundWindow()
        if window == self._window and not again:
            return
        self._window, self._presses = window, {}
        pid = wintypes.DWORD()
        thread = user32.GetWindowThreadProcessId(window, ctypes.byref(pid)) if window else 0
        known = recognise(_exe(pid.value)) if self._config and pid.value else None
        if known:
            spec, version = known
            self._live = spec.key == "live"
            if _takes_shortcuts(spec, window):
                self._presses = for_daw(self._config, spec, version)
            self._presses = {**self._presses, **for_monitor(self._config.monitor_shortcuts)}  # in any window of the DAW, and over its own
            before, layout = (self.labels, self.blocked, self._layout), user32.GetKeyboardLayout(thread)
            self.labels, self.blocked, self._layout = _labels(layout), _is_out_of_reach(pid.value), _layout_hints(layout)
            if before != (self.labels, self.blocked, self._layout):
                self.on_change()
        self._listen(bool(self._presses))

    def _listen(self, on: bool) -> None:
        # Always start afresh: Windows drops a hook silently when it was ever too slow.
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        self._held.clear()
        self._waiting.clear()
        if on:
            self._hook = user32.SetWindowsHookExW(13, self._on_key_pointer, kernel32.GetModuleHandleW(None), 0)
            if not self._hook:
                log.warning("Windows refused to listen to keys (%s)", ctypes.get_last_error())

    def _on_key(self, code, kind, pointer) -> int:
        """Windows calls this for every key, and waits for the answer. 1 hides the key from the DAW."""
        try:
            if code == 0 and self._takes(ctypes.cast(pointer, ctypes.POINTER(_KeyEvent)).contents):
                return 1
        except Exception:
            log.exception("A key could not be handled")
        return user32.CallNextHookEx(None, code, kind, pointer)

    def _takes(self, event: _KeyEvent) -> bool:
        if event.extra == OURS or event.vk == CHARACTER:
            return False
        # Software keyboards may leave the place out
        scan = event.scan | (0xE000 if event.flags & EXTENDED else 0) if event.scan else user32.MapVirtualKeyExW(
            event.vk, TO_LONG_SCAN, user32.GetKeyboardLayout(0))
        place = PLACE_OF.get(scan)
        if event.flags & RELEASED:
            return self._held.pop(place, None) is not None
        if not event.flags & INJECTED:  # what a person pressed, not a program
            self._saw(place)
        if place in self._held:  # still down, this is the keyboard repeating it
            press = self._held[place]
            if press and press.repeat:
                self._soon(press)
            return press is not None
        modifiers = _held_modifiers()
        if place is None or modifiers is None:
            return False
        keys = combination(modifiers, place)
        press = self._presses.get(keys)
        if press is None:
            return False
        if user32.GetForegroundWindow() != self._window or not press.does and not self._has_key(press.key) or not self._is_free(keys):
            self._held[place] = None
            return False
        self._held[place] = press
        self._soon(press)
        return True

    def _saw(self, place: Optional[str]) -> None:
        """A key that somebody pressed. A number-pad key or the one beside the left Shift says something about the keyboard, once:
        one lookup per key, since Windows waits for _takes."""
        kind = TELLING.get(place)
        if kind and not self._seen[kind]:
            self._seen = {**self._seen, kind: True}  # a new dict, for the thread that reads hints
            self.on_change()

    def _look_at_keyboards(self) -> None:
        """Once per start, on a thread of its own: opening devices can take a moment."""
        try:
            found = _keyboard_names(), _has_battery()
        except Exception:
            log.exception("What the keyboards are called can't be read")
            return
        if found != self._keyboards:
            self._keyboards = found
            self.on_change()

    def _has_key(self, key: str) -> bool:
        """On many keyboards "[" takes AltGr. Then the key you pressed stays the DAW's, instead of doing nothing at all."""
        if _find_key(key, user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(self._window, None))):
            return True
        log.info("There is no key for %r on this keyboard", key)
        return False

    def _is_free(self, keys: str) -> bool:
        """Not typing and not in a plugin. When that's unclear, only keys that don't write anything are safe."""
        typing = self._typing.ask(ASK_SECONDS) if self._live else _typing_in_fl(self._window)
        return not types_text(keys) if typing is None else not typing

    def _soon(self, press: Press) -> None:
        """Keys can't be pressed while Windows waits for an answer about another one."""
        self._waiting.append(press)
        self._post(WM_PRESS)

    def _send(self, press: Press) -> None:
        if user32.GetForegroundWindow() != self._window:
            return
        if press.does:  # Audio Monitor's: here, and not where Windows waits for the hook's answer
            self.on_action(press.does)
            return
        layout = user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(self._window, None))
        found = _find_key(press.key, layout)
        if not found:
            return
        vk, scan, extra = found
        wanted = press.modifiers | extra
        down = {name: [key for key in HOLDS[name] if user32.GetAsyncKeyState(key) < 0] for name in MODIFIERS}
        missing = [HOLDS[name][0] for name in MODIFIERS if name in wanted and not down[name]]
        in_the_way = [key for name in MODIFIERS if name not in wanted for key in down[name]]
        hide_alt = [(NOTHING_KEY, True), (NOTHING_KEY, False)] if set(in_the_way) & set(HOLDS["Alt"]) else []

        events = [
            *hide_alt,
            *[(key, False) for key in in_the_way],
            *[(key, True) for key in missing],
            (vk, True), (vk, False),
            *[(key, False) for key in reversed(missing)],
            *[(key, True) for key in in_the_way],
            *hide_alt,
        ]
        inputs = (_Input * len(events))()
        for each, (key, pressed) in zip(inputs, events):
            place = scan if key == vk else user32.MapVirtualKeyExW(key, TO_SCAN, layout)
            extended = key in EXTENDED_KEYS or place > 0xFF
            each.type = 1
            each.any.key = _KeyInput(key, place & 0xFF, (0 if pressed else 2) | (1 if extended else 0), 0, OURS)
        user32.SendInput(len(inputs), inputs, ctypes.sizeof(_Input))


def _takes_shortcuts(spec: DawSpec, window) -> bool:
    """The DAW's own windows, not its dialogs or Live's plugins. FL Studio can also detach its piano roll and others.

    Live's Settings and dialogs are the same kind of window as its main one, but they belong to that one and don't have its title.
    """
    window_class = _class(window)
    if spec.key == "live":
        return window_class == spec.main_class and (not user32.GetWindow(window, GW_OWNER) or bool(spec.title_suffix.search(_title(window))))
    return window_class == spec.main_class or window_class.startswith("T") and window_class.endswith("Form")


def _held_modifiers() -> Optional[List[str]]:
    """None for combinations that belong to Windows or type a character."""
    def down(key):
        return user32.GetAsyncKeyState(key) < 0

    alt_gr = down(0xA5) and down(0xA2)  # the right Alt key of many keyboards also holds the left Ctrl
    if alt_gr or any(map(down, WINDOWS_KEYS)):
        return None
    return [name for name in MODIFIERS if any(map(down, HOLDS[name]))]


def _find_key(key: str, layout) -> Optional[Tuple[int, int, frozenset]]:
    """Key code, scan code, and what has to be held to reach it."""
    if key in PLACES:
        return NUMPAD.get(key) or user32.MapVirtualKeyExW(PLACES[key], SCAN_TO_KEY, layout), PLACES[key], frozenset()
    if key.isascii() and key.isalnum():
        return ord(key.upper()), user32.MapVirtualKeyExW(ord(key.upper()), TO_SCAN, layout), frozenset()
    found = user32.VkKeyScanExW(key, layout)
    if found == -1 or found >> 8 & 0b110:  # needs Ctrl or Alt, which would make it another shortcut
        return None
    return found & 0xFF, user32.MapVirtualKeyExW(found & 0xFF, TO_SCAN, layout), frozenset({"Shift"} if found >> 8 & 1 else ())


def _labels(layout) -> Dict[str, str]:
    labels = {}
    for place, usual in US_LABELS.items():
        key = user32.MapVirtualKeyExW(PLACES[place], SCAN_TO_KEY, layout)
        character = chr(user32.MapVirtualKeyExW(key, TO_CHARACTER, layout) & 0xFFFF)
        capital = "İ" if character == "i" else character.upper()  # Turkish keyboards have it on another key than I
        character = capital if len(capital) == 1 else character  # there is no big "ß"
        if character != usual and character.isprintable() and character.strip():
            labels[place] = character
    return labels


def _layout_hints(layout) -> Tuple[str, str, Optional[bool]]:
    """What a keyboard layout says about the keyboard: its number ("04070407" is German), "jis" for a Japanese keyboard, and whether it
    has AltGr: a sign that often needs it takes Ctrl and Alt there."""
    shape = "jis" if user32.GetKeyboardType(0) == 7 else ""
    if not layout:
        return "", shape, None
    altgr = any(found != -1 and found >> 8 & 6 == 6 for found in (user32.VkKeyScanExW(sign, layout) for sign in ALTGR_SIGNS))
    return f"{layout & 0xFFFFFFFF:08x}", shape, altgr


def _has_battery() -> Optional[bool]:
    """Mostly whether this is a laptop. None when Windows can't tell."""
    status = _PowerStatus()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(status)) or status.battery == 255:
        return None
    return status.battery != 128


def _raw_keyboards() -> List[str]:
    """Where Windows has each keyboard, for _product()."""
    count, size = wintypes.UINT(), ctypes.sizeof(_RawInputDevice)
    if user32.GetRawInputDeviceList(None, ctypes.byref(count), size) == ERROR or not count.value:
        return []
    devices = (_RawInputDevice * count.value)()
    found = user32.GetRawInputDeviceList(devices, ctypes.byref(count), size)
    paths = []
    for device in devices[:0 if found == ERROR else found]:
        length = wintypes.UINT()
        if device.type != RIM_TYPEKEYBOARD or user32.GetRawInputDeviceInfoW(device.handle, RIDI_DEVICENAME, None, ctypes.byref(length)) == ERROR or not length.value:
            continue
        name = ctypes.create_unicode_buffer(length.value)
        if user32.GetRawInputDeviceInfoW(device.handle, RIDI_DEVICENAME, name, ctypes.byref(length)) not in (0, ERROR):
            paths.append(name.value)
    return paths


def _product(path: str) -> Optional[str]:
    """What a keyboard calls itself, like "Keychron K6". It's opened without any access, which is enough to ask that and reads no keys."""
    if hid is None:
        return None
    handle = kernel32.CreateFileW(path, 0, 3, None, 3, 0, None)  # shared for reading and writing, OPEN_EXISTING
    if handle in (None, INVALID):
        return None
    try:
        name = ctypes.create_unicode_buffer(127)  # HID strings have at most 126 characters
        return name.value if hid.HidD_GetProductString(handle, name, ctypes.sizeof(name)) else None
    finally:
        kernel32.CloseHandle(handle)


def _keyboard_names() -> List[str]:
    return keyboard_names(_product(path) for path in _raw_keyboards())


def _typing_in_fl(window) -> Optional[bool]:
    focus, caret = _focus(window)
    if not focus:
        return None
    return bool(caret) or _class(focus).endswith("Edit") or any(
        _fl_class(parent) == "TWrapperPluginForm" for parent in _parents(focus))


def _is_out_of_reach(pid: int) -> bool:
    """Windows doesn't let us see or press keys in programs that run as administrator."""
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return False
    token = wintypes.HANDLE()
    try:
        if advapi32.OpenProcessToken(process, 8, ctypes.byref(token)):  # TOKEN_QUERY
            kernel32.CloseHandle(token)
            return False
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
    finally:
        kernel32.CloseHandle(process)


class _Question:
    def __init__(self):
        self.answer: Optional[bool] = None
        self.answered = threading.Event()


class _TypingCheck:
    """Asks Live, since version 12, whether a text field has the focus. It tells screen readers the same.

    Live answers on its own time, so the question is asked on another thread and given up on when it takes long.
    """

    def __init__(self):
        self._questions: Optional[queue.Queue] = None
        self._busy = False

    def ask(self, seconds: float) -> Optional[bool]:
        """None: no answer, or not in time."""
        if self._busy:
            return None
        if not self._questions:
            self._questions = queue.Queue()
            threading.Thread(target=self._run, name="typing", daemon=True).start()
        question, self._busy = _Question(), True
        self._questions.put(question)
        question.answered.wait(seconds)
        return question.answer

    def _run(self) -> None:
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx(None, 0)
        automation = ctypes.c_void_p()
        failed = ole32.CoCreateInstance(_guid("ff48dba4-60ef-4201-aa87-54103eef594e"), None, 1,
                                        _guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), ctypes.byref(automation))
        if failed:
            log.warning("UI Automation isn't available (%#x)", failed & 0xFFFFFFFF)
        while True:
            question = self._questions.get()
            question.answer = None if failed else self._look(automation)
            self._busy = False
            question.answered.set()

    @staticmethod
    def _look(automation) -> Optional[bool]:
        element, kind = ctypes.c_void_p(), ctypes.c_int()
        if _call(automation, 8, ctypes.byref(element)) or not element:  # GetFocusedElement
            return None
        failed = _call(element, 21, ctypes.byref(kind))  # get_CurrentControlType
        _call(element, 2)  # Release
        if failed or kind.value in (WINDOW, PANE):  # older versions only say "the window"
            return None
        return kind.value in (EDIT, DOCUMENT)


def _guid(text: str):
    import uuid

    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(thing, method: int, *arguments) -> int:
    """Call a COM method by its position in the interface."""
    table = ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    kinds = [ctypes.c_void_p] * (1 + len(arguments))
    return ctypes.WINFUNCTYPE(ctypes.c_long, *kinds)(table[method])(thing, *arguments)
