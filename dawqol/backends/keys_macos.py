"""Shortcuts on a Mac: notices your keys while a DAW is in front, and presses the DAW's own keys instead.

It does the same as keys_windows.py, with Command for Ctrl and Option for Alt (see shortcuts.py). Keys are only looked at while a DAW that has
shortcuts is in front, and only once somebody has allowed it. No key is stored or sent anywhere. In a text field and in plugin windows
everything is left alone, so typing a name just works. Not in FL Studio's own names and searches: FL tells macOS nothing about them, so there
only its windows count (_elsewhere_in_fl), and the pages say so.

Every key on this Mac waits for the thread that looks at it. So that one only decides, another one asks the DAW whether somebody is typing,
and a third one presses the keys.

Keyboards outside the US have one key more, beside the left Shift. A Mac mixes it up with the one below Escape, and so do Chrome and Safari,
where people set up their shortcuts. So here too that one is IntlBackslash, and the one beside Shift is Backquote.

What it finds out about the keyboard goes to the Shortcuts page, so that it draws the right one (hints): the kind of keyboard macOS says it
is, the names keyboards give themselves, whether one is built in, and whether a number-pad key or the one below Escape was ever pressed,
never which one.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable, Dict, FrozenSet, List, NamedTuple, Optional, Set, Tuple

from ..config import Config
from ..daws import DAWS, DawSpec, recognise
from ..shortcuts import MODIFIERS, PLACES, Press, TELLING, combination, for_daw, keyboard_names, types_text
from . import mac
from .macos import SETTINGS, holds, named, near, size, visible

log = logging.getLogger(__name__)

LOOK_SECONDS = 0.25  # how often to check which program is in front
ASK_SECONDS = 0.15  # macOS gives up on us after about one
PRESS_SECONDS = 0.02  # how long a key is down, and the pause after it: FL misses faster ones. Live takes half a second for "while it's held"
LONGEST_WAIT = 60.0  # between two tries when macOS doesn't let us look at keys


class Modifier(NamedTuple):
    name: str
    bit: int  # in what's held with a key
    own: int  # the same for this very key, left or right


MODIFIER_KEYS = {
    0x37: Modifier("Ctrl", 1 << 20, 0x08), 0x36: Modifier("Ctrl", 1 << 20, 0x10),  # Command
    0x38: Modifier("Shift", 1 << 17, 0x02), 0x3C: Modifier("Shift", 1 << 17, 0x04),
    0x3A: Modifier("Alt", 1 << 19, 0x20), 0x3D: Modifier("Alt", 1 << 19, 0x40),  # Option
    0x3B: Modifier("Control", 1 << 18, 0x01), 0x3E: Modifier("Control", 1 << 18, 0x2000),
}
OWN_BITS = sum(each.own for each in MODIFIER_KEYS.values())
BITS = {each.name: each.bit for each in MODIFIER_KEYS.values()}
LEFT = {"Ctrl": 0x37, "Shift": 0x38, "Alt": 0x3A, "Control": 0x3B}
FN, KEYPAD = 1 << 23, 1 << 21  # what a Mac says with every arrow and F key, and with the keys of the keypad
MEANT = {("live", "Delete"): "Backspace", ("fl", "Insert"): "NumpadEnter"}  # few of its keyboards have these. For FL Fn and Return are Insert

CODES = {place: code for code, place in enumerate((
    "KeyA KeyS KeyD KeyF KeyH KeyG KeyZ KeyX KeyC KeyV IntlBackslash KeyB KeyQ KeyW KeyE KeyR KeyY KeyT Digit1 Digit2 Digit3 Digit4 Digit6 Digit5 "
    "Equal Digit9 Digit7 Minus Digit8 Digit0 BracketRight KeyO KeyU BracketLeft KeyI KeyP Enter KeyL KeyJ Quote KeyK Semicolon Backslash Comma Slash "
    "KeyN KeyM Period Tab Space Backquote Backspace").split())}
CODES.update({
    "Escape": 0x35, "Home": 0x73, "PageUp": 0x74, "Delete": 0x75, "End": 0x77, "PageDown": 0x79,
    "ArrowLeft": 0x7B, "ArrowRight": 0x7C, "ArrowDown": 0x7D, "ArrowUp": 0x7E, "Insert": 0x72,
    "NumpadDecimal": 0x41, "NumpadMultiply": 0x43, "NumpadAdd": 0x45, "NumpadDivide": 0x4B, "NumpadEnter": 0x4C, "NumpadSubtract": 0x4E,
    **{f"Numpad{digit}": code for digit, code in enumerate((0x52, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5B, 0x5C))},
    **{f"F{number}": code for number, code in enumerate((0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F, 0x69, 0x6B, 0x71, 0x6A,
                                                         0x40, 0x4F, 0x50, 0x5A), 1)},
})
PLACE_OF = {code: place for place, code in CODES.items()}
ON_KEYPAD = {code for place, code in CODES.items() if place.startswith("Numpad")}
SAID_WITH = {**{CODES[place]: FN for place in ("Home", "End", "PageUp", "PageDown", "Delete", "Insert", *(f"F{number}" for number in range(1, 21)))},
             **{CODES[f"Arrow{way}"]: FN | KEYPAD for way in ("Left", "Right", "Up", "Down")}, **dict.fromkeys(ON_KEYPAD, KEYPAD)}
US_LABELS = {
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]", "Semicolon": ";", "Quote": "'",
    "Backquote": "`", "Backslash": "\\", "IntlBackslash": "\\", "Comma": ",", "Period": ".", "Slash": "/",
    **{place: place[-1] for place in PLACES if place.startswith(("Key", "Digit"))},
}
ALONE, WITH_SHIFT, WITH_COMMAND = frozenset(), frozenset({"Shift"}), frozenset({"Command"})
WRITING = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
SAYS_NOTHING = {None, "AXApplication", "AXWindow", "AXUnknown"}  # when only this has the keyboard, the DAW doesn't tell


class Keyboard:
    """What's on the keys, and which one to press for a character. Read it on the main thread only."""

    def __init__(self):
        self._typed, self._latin = mac.characters(), mac.characters(latin=True)

    def labels(self) -> Dict[str, str]:
        """What's printed on the keys, where it differs from a US keyboard."""
        labels = {}
        for place, usual in US_LABELS.items():
            character = self._typed.get((CODES[place], ALONE), usual)
            if character.upper() != usual:
                labels[place] = character.upper() if len(character.upper()) == 1 else character[0]  # there is no big "ß"
        return labels

    def types(self, code: int) -> str:
        """The letter that Command and this key are for a DAW."""
        return self._typed.get((code, WITH_COMMAND), US_LABELS.get(PLACE_OF.get(code), "")).lower()

    def find(self, key: str, modifiers: FrozenSet[str], daw: str) -> Optional[Tuple[int, bool]]:
        """The key's code, and whether it takes Shift to get there."""
        key = MEANT.get((daw, key), key)
        if key in CODES:
            return CODES[key], False
        if key.isascii() and key.isdigit():
            return CODES[f"Digit{key}"], False
        letter = key.isascii() and key.isalpha()
        for typed in (self._typed, self._latin):
            for held in (*([WITH_COMMAND] if "Ctrl" in modifiers else []), ALONE, *([] if letter else [WITH_SHIFT])):
                codes = [code for (code, its), character in typed.items() if its == held and character.lower() == key.lower()]
                if codes:
                    return min(codes, key=lambda code: (code in ON_KEYPAD, code)), held == WITH_SHIFT
        if letter:  # nobody knows what's on the keys
            return CODES[f"Key{key.upper()}"], False
        return None


def _keyboards_of(devices: List[dict]) -> Tuple[List[str], Optional[bool]]:
    """From what macOS says about its devices: the names of the keyboards that aren't built in, and whether one is (a laptop's).
    ([], None) when it says nothing about keyboards."""
    keyboards = [each for each in devices if each.get("PrimaryUsagePage") == 1 and each.get("PrimaryUsage") == 6]
    if not keyboards:
        return [], None
    return (keyboard_names(each.get("Product") for each in keyboards if each.get("Built-In") is not True),
            any(each.get("Built-In") is True for each in keyboards))


class ShortcutKeys:
    """on_change runs on one of its threads, or on the main one."""

    def __init__(self, on_change: Callable[[], None] = lambda: None):
        self.on_change = on_change
        self.labels: Dict[str, str] = {}  # what's printed on the keys, where it differs from a US keyboard
        self.blocked = False  # another app keeps all keys to itself, often one that waits for a password
        self._secret_check = 0.0
        self._keyboard: Optional[Keyboard] = None
        self._config: Optional[Config] = None
        self._looked: Tuple[int, Optional[Config]] = (0, None)  # who was in front when we last looked, and what was set up then
        self._pid = 0
        self._spec: Optional[DawSpec] = None
        self._presses: Dict[str, Press] = {}
        self._held: Dict[str, Optional[Press]] = {}  # keys that are down. None: that press went to the DAW
        self._down: Set[int] = set()  # Shift and its like, the ones that somebody really holds
        self._tap: Optional[mac.Tap] = None
        self._afresh = False
        self._changes, self._unsure = mac.Changes(), False  # unsure: somebody changed what apps may do, maybe this one
        self._since, self._check, self._not_before, self._wait = 0.0, 0.0, 0.0, 1.0
        self._typing = _TypingCheck()
        self._waiting: queue.Queue = queue.Queue()
        self._stopping = False
        self._wake = threading.Event()
        self._listening = [threading.Thread(target=self._run, name="keys", daemon=True), threading.Thread(target=self._press_keys, name="presses", daemon=True)]
        self._told: tuple = ()
        self._kind = ""  # what macOS says the keyboard is: "ansi", "iso" or "jis"
        self._keyboards: Tuple[List[str], Optional[bool]] = ([], None)  # their names, and whether one is built in
        self._seen = {"pad": False, "iso": False}  # see TELLING
        self._looking = threading.Thread(target=self._look_at_keyboards, name="keyboards", daemon=True)

    # Called from other threads

    def start(self) -> None:
        """On the main thread, because macOS only says there what's on the keys."""
        self._kind = mac.keyboard_kind()
        self._read_keyboard()
        self._told = mac.when_keyboard_changes(self._read_keyboard), mac.when_awake(self._start_afresh)
        for thread in self._listening:
            thread.start()
        self._looking.start()

    def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        self._waiting.put(None)
        for thread in self._listening:
            if thread.is_alive():
                thread.join(timeout=2)

    def configure(self, config: Optional[Config]) -> None:
        """No config means rest."""
        self._config = config
        self._wake.set()

    @property
    def hints(self) -> dict:
        """What the Shortcuts page may know about this keyboard, so that it draws the right one (api/keyboards.py checks it): never a key."""
        names, laptop = self._keyboards
        return {"layout": "", "shape": self._kind, "altgr": None, "laptop": laptop, "names": list(names), "seen": dict(self._seen)}

    def _read_keyboard(self) -> None:
        try:
            self._keyboard = Keyboard()
        except (OSError, AttributeError, ValueError):
            log.exception("What's on the keys can't be read")
            return
        labels, kind = self._keyboard.labels(), mac.keyboard_kind()  # a keyboard that comes changes the layout too
        if (labels, kind) != (self.labels, self._kind):
            self.labels, self._kind = labels, kind
            self.on_change()

    def _start_afresh(self) -> None:
        self._afresh = True

    def _saw(self, place: Optional[str]) -> None:
        """A key that somebody pressed. A number-pad key or the one below Escape says something about the keyboard, once."""
        kind = TELLING.get(place)
        if kind and not self._seen[kind]:
            self._seen = {**self._seen, kind: True}  # a new dict, for the thread that reads hints
            self.on_change()

    def _look_at_keyboards(self) -> None:
        """Once per start, on a thread of its own: ioreg takes a moment."""
        try:
            found = _keyboards_of(mac.hid_devices())
        except Exception:
            log.exception("What the keyboards are called can't be read")
            return
        if found != self._keyboards:
            self._keyboards = found
            self.on_change()

    # The thread that every key goes through

    def _run(self) -> None:
        while not self._stopping:
            try:
                self._look()
            except Exception:
                log.exception("Shortcuts failed, will keep trying")
            if self._tap:
                self._tap.turn(LOOK_SECONDS)
            else:
                self._wake.wait(LOOK_SECONDS)
                self._wake.clear()
        self._listen(False)

    def _look(self) -> None:
        """Listen while the app in front is a DAW that has shortcuts."""
        if self._changes.any():  # once nobody allows it any more, every key of this Mac waits for us, for good
            self._listen(False)
            self._unsure, self._not_before, self._wait = True, 0.0, 1.0
        now = mac.front(), self._config
        if now != self._looked:
            self._looked, self._presses, self._pid, self._spec = now, {}, 0, None
            pid, config = now
            exe = next((exe for each, exe in mac.open_apps(*(spec.bundle for spec in DAWS)) if each == pid), None) if config and pid else None
            known = recognise(exe) if exe else None
            if known:
                self._pid, self._spec, self._presses = pid, known[0], for_daw(config, *known)
            self._not_before, self._wait = 0.0, 1.0
            self._listen(bool(self._presses))
        elif self._presses:
            if self._tap and time.monotonic() >= self._check:
                self._check = time.monotonic() + 1
                if mac.allowed() != "all":
                    self._listen(False)
                    self._not_before = time.monotonic() + 3
            if self._afresh or not self._tap or not self._tap.works:
                self._listen(True)
        self._hidden_keys()

    def _hidden_keys(self) -> None:
        """While another app hides the keys (a password, or Terminal's Secure Keyboard Entry), nobody's shortcuts work. The page says so."""
        if time.monotonic() < self._secret_check:
            return
        self._secret_check = time.monotonic() + 1
        blocked = mac.is_secret() and (self.blocked or bool(self._presses))  # it stays while somebody reads that on the page, in the browser
        if blocked != self.blocked:
            self.blocked = blocked
            self.on_change()

    def _listen(self, on: bool) -> None:
        # Always start afresh: macOS stops listening for us silently when it was ever too slow, or when the Mac was asleep.
        self._afresh = False
        if self._tap:
            if self._tap.slowest > 0.3:
                log.info("A key had to wait %.2f s", self._tap.slowest)
            self._tap.close()
            self._tap = None
            if time.monotonic() - self._since > LONGEST_WAIT:  # it worked for long, so what stopped it isn't there to stay
                self._not_before, self._wait = 0.0, 1.0
        self._held.clear()
        if not on or time.monotonic() < self._not_before:
            return
        self._not_before, self._wait = time.monotonic() + self._wait, min(2 * self._wait, LONGEST_WAIT)
        if (mac.allowed_afresh() if self._unsure else mac.allowed()) != "all":
            self._wait = min(self._wait, 2.0)  # they may be about to
            return
        self._unsure = False
        try:
            self._tap = mac.Tap(self._on_key)
        except OSError as error:
            log.warning("Shortcuts don't work: %s", error)
            return
        self._since = time.monotonic()
        self._down = {code for code in MODIFIER_KEYS if mac.is_down(code)}

    def _on_key(self, kind: int, code: int, held: int, repeated: bool) -> bool:
        """True hides the key from the DAW."""
        if kind == mac.MODIFIER:
            key = MODIFIER_KEYS.get(code)
            if key:
                (self._down.add if held & (key.own if held & OWN_BITS else key.bit) else self._down.discard)(code)
            return False
        place = PLACE_OF.get(code)
        if kind == mac.UP:
            return self._held.pop(place, None) is not None
        if repeated:
            press = self._held.get(place)
            if press and press.repeat and self._waiting.empty():
                self._waiting.put(press)
            return press is not None
        self._saw(place)
        self._held.pop(place, None)
        if place is None or held & BITS["Control"]:
            return False
        if held & FN and place.startswith(("Key", "Digit")):  # with Globe or Fn it's macOS's own, like Globe+F for full screen
            return False
        keys = combination([name for name in MODIFIERS if held & BITS[name]], place)
        press = self._presses.get(keys)
        if press is None:
            return False
        if mac.front() != self._pid or not self._has_key(press) or not self._is_free(keys):
            self._held[place] = None
            return False
        self._held[place] = press
        self._waiting.put(press)
        return True

    def _has_key(self, press: Press) -> bool:
        """On many keyboards "[" takes Option. Then the key you pressed stays the DAW's, instead of doing nothing at all."""
        if self._keyboard and self._keyboard.find(press.key, press.modifiers, self._spec.key):
            return True
        log.info("There is no key for %r on this keyboard", press.key)
        return False

    def _is_free(self, keys: str) -> bool:
        """Not typing and not in a plugin. When that's unclear, only keys that don't write anything are safe."""
        typing = self._typing.ask(self._pid, self._spec, ASK_SECONDS)
        return not types_text(keys) if typing is None else not typing

    # The thread that presses keys

    def _press_keys(self) -> None:
        while True:
            press = self._waiting.get()
            if press is None or self._stopping:
                return
            try:
                self._send(press)
            except Exception:
                log.exception("A shortcut failed")

    def _send(self, press: Press) -> None:
        pid, spec = self._pid, self._spec
        if not spec or mac.front() != pid:
            return
        found = self._keyboard.find(press.key, press.modifiers, spec.key)
        if not found:
            return  # it's another keyboard since then
        code, shifted = found
        wanted = press.modifiers | (WITH_SHIFT if shifted else ALONE)
        if wanted == {"Ctrl"} and self._keyboard.types(code) == "q":
            log.info("Command and Q would quit the DAW")
            return
        said_with = SAID_WITH.get(code, 0) | (FN if press.key == "Insert" else 0)
        # A DAW can also notice for itself when these are pressed and released, so it may not be enough to say with a key what's held
        held = set(self._down)
        in_the_way = [each for each in held if MODIFIER_KEYS[each].name not in wanted]
        missing = [LEFT[name] for name in sorted(wanted) if not any(MODIFIER_KEYS[each].name == name for each in held)]

        def change(key: int, down: bool) -> None:
            (held.add if down else held.discard)(key)
            mac.send(pid, key, down, bits())

        def bits() -> int:
            return sum(MODIFIER_KEYS[each].own for each in held) | sum({MODIFIER_KEYS[each].bit for each in held})

        for each in in_the_way:
            change(each, False)
        for each in missing:
            change(each, True)
        for down in (True, False):
            mac.send(pid, code, down, bits() | said_with * down)  # with a released key they'd stay: "Fn" is held from then on
            time.sleep(PRESS_SECONDS)
        for each in reversed(missing):
            if each not in self._down:
                change(each, False)
        for each in in_the_way:
            if each in self._down:  # still
                change(each, True)


class _Question:
    def __init__(self, pid: int, spec: DawSpec):
        self.pid, self.spec = pid, spec
        self.answer: Optional[bool] = None
        self.answered = threading.Event()


class _TypingCheck:
    """Asks the DAW whether a text field has the keyboard. Live tells screen readers the same since version 12.

    The DAW answers on its own time, so the question is asked on another thread and given up on when it takes long.
    """

    def __init__(self):
        self._questions: Optional[queue.Queue] = None
        self._busy = False

    def ask(self, pid: int, spec: DawSpec, seconds: float) -> Optional[bool]:
        """None: no answer, or not in time."""
        if self._busy:
            return self._question.answer if self._question.pid == pid else None  # it still waits, but maybe that's known already
        if not self._questions:
            self._questions = queue.Queue()
            threading.Thread(target=self._run, name="typing", daemon=True).start()
        question = self._question = _Question(pid, spec)
        self._busy = True
        self._questions.put(question)
        question.answered.wait(seconds)
        return question.answer

    def _run(self) -> None:
        while True:
            question = self._questions.get()
            try:
                question.answer = self._look(question.pid, question.spec, lambda early: setattr(question, "answer", early))
            except mac.NoAnswer:
                pass
            except Exception:
                log.exception("Can't tell whether somebody is typing")
            self._busy = False
            question.answered.set()

    @staticmethod
    def _look(pid: int, spec: DawSpec, early: Callable[[Optional[bool]], None] = lambda _: None) -> Optional[bool]:
        """Also True in another window than the DAW's main one, and in what opens above every app, like Spotlight. early: gets what
        holds while the DAW is too busy to answer."""
        elsewhere = None
        if spec.key == "fl":  # mostly macOS knows that by itself, however busy FL is
            elsewhere = _elsewhere_in_fl(pid, spec)
            early(elsewhere)
        if mac.has_keyboard() not in (0, pid):  # macOS asks the app in front for that too
            return True
        program = mac.program(pid)
        field = mac.ask(program, "AXFocusedUIElement")
        kind = None if field is None else mac.ask(field, "AXRole")
        if kind in WRITING:
            # Live calls the title bar of a track a text field too, while nobody renames it. Then letters are Live's, but nothing else
            return True if spec.key != "live" or mac.ask(field, "AXSelectedTextRange") is not None else None
        if spec.key == "fl":
            return elsewhere
        window = mac.ask(program, "AXFocusedWindow")
        title = "" if window is None else str(mac.ask(window, "AXTitle") or "")
        if title.lower() in SETTINGS or spec.plugin_title.match(title):
            return True
        return None if kind in SAYS_NOTHING else False


def _elsewhere_in_fl(pid: int, spec: DawSpec) -> Optional[bool]:
    """FL doesn't tell which of its windows has the keyboard, only which one is on top and which one the mouse is on."""
    shown, point = visible([pid]).get(pid, []), mac.pointer()
    under = next((each for each in shown if holds(each.place, point)), None)
    usual = [each for each in shown if not each.layer]
    window = under if under and under.layer else usual[0] if usual and usual[0] != max(usual, key=size) else None
    if not window:
        return False
    title = next((each.title for each in named(pid, shown) if near(each.place, window.place)), "").lower()
    if spec.title_suffix.search(title):  # its main window, in front of a bigger one of its own
        return False
    if any(words and title.startswith(name) for name, words in spec.native.items()):  # its own Mixer can be in a window too
        return False
    # A plugin's window has a second one inside it. Without that it can be FL's own, and then only letters are in doubt
    double = any(each is not window and each.layer and (holds(window.place, each.place[:2]) or holds(each.place, window.place[:2])) for each in shown)
    return True if double or not window.layer else None
