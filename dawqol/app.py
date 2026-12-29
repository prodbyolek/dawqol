"""The loader on screen: a tray icon, and one small window for logging in. The rest is on dawqol.com."""

from __future__ import annotations

import functools
import getpass
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

from PySide6.QtCore import QCoreApplication, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, __version__, allow, autostart, install, system
from .backends import get_fl, get_live, get_shortcut_keys, get_window_lister
from .catch import Catcher
from .cleaner import Cleaner
from .config import SITE, Config, config_path, data_dir, forget_config, load_config, save_config
from .daws import DAWS, find_daws
from .discord import DiscordPresence
from .downloads import Downloads
from .engine import Engine, EngineState
from .folders import Folders, come_forward
from .keep import forget_login, load_login, save_login
from .link import Link, LinkState
from .login import Login
from .fl_skins import FlSkins, download
from .monitor_host import MonitorHost
from .skins import Skins
from .system import MAC, mac_version
from .telegram import STOP_SECONDS, Telegram
from .update import Updater
from .installs import Installs
from .stats import Stats, fan_out

if not MAC:
    from .monitor_plugin import Plugin

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
WIDTH, HEIGHT, MARGIN = 400, 450, 34
LEAVE_SECONDS = 300  # how long logging out waits for Telegram to take back what dawqol put on its schedule
QUIT_SECONDS = 5  # how long quitting waits for that before this computer's dawqol login ends anyway
# How long a newer loader waits for the running one to quit when it takes over: a message on its way to Telegram gets
# its result written first, and leaving logs out of Telegram (Telegram.stop()), or the next start would send it again.
# The rest is for the connection to dawqol.com, the other helpers and the engine, which each wait for their threads and programs up
# to a time limit of their own, and for ending the dawqol login of a Log out that's under way (_finish_leaving): under a minute
# together, as tests/test_telegram.py counts it from them. And room for what has no time limit.
TAKE_OVER_SECONDS = QUIT_SECONDS + STOP_SECONDS + 75
# The site's colours: its night, its words, and the iris of what you press (site/hero.css)
BACKGROUND, FIELD, EDGE, TEXT, SOFT, PROBLEM = "#0c0c21", "#0e0e27", "#6a69a8", "#f2f1ff", "#bebde3", "#ff8fa0"
ACCENT, ACCENT_LIGHT, ACCENT_DEEP, ON_ACCENT = "#8f7dff", "#cbc2ff", "#2b2170", "#0c0a26"
STYLE = f"""
QWidget#window {{ background: {BACKGROUND}; }}
QLabel {{ color: {SOFT}; background: transparent; }}
QLabel#problem {{ color: {PROBLEM}; }}
QLabel#number {{ color: {ACCENT_LIGHT}; font-weight: 600; }}
"""
MENU = f"""
QMenu {{ background: #151535; color: {TEXT}; border: 1px solid #34346a; border-radius: 10px; padding: 6px; }}
QMenu::item {{ padding: 8px 26px 8px 14px; border-radius: 7px; }}
QMenu::item:selected {{ background: #302d6c; }}
QMenu::item:disabled {{ color: #9190c0; background: transparent; }}
QMenu::separator {{ height: 1px; background: #24244b; margin: 6px 8px; }}
"""


def down(box: QRectF, *colours: str) -> QLinearGradient:
    """These colours from the top of the box to its bottom, the middle one just above the half, as on the site."""
    light = QLinearGradient(box.topLeft(), box.bottomLeft())
    for at, colour in zip((0, 0.46, 1) if len(colours) == 3 else (0, 1), colours):
        light.setColorAt(at, QColor(colour))
    return light


def by_keyboard(widget: QWidget) -> bool:
    """Whether somebody gets around with the Tab key and is here: only then there's a ring around it."""
    return widget.hasFocus() and widget.window().testAttribute(Qt.WidgetAttribute.WA_KeyboardFocusChange)


class Headline(QLabel):
    """A headline in the site's font. That's not on the computer, so the words are pictures, below the window's own in login.png."""

    PLACES = {"Connect this computer": 450, "Finish in your browser": 498}  # how far down they are: branding/loader-window.html

    def __init__(self, scene: QPixmap):
        super().__init__()
        self._scene = scene
        self.setFixedSize(WIDTH - 2 * MARGIN, 48)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(self.rect(), self._scene, QRect(QPoint(0, 2 * self.PLACES[self.text()]), 2 * self.size()))


class Button(QPushButton):
    """The site's two kinds of button: iris for the main thing to do, quiet glass for the rest."""

    def __init__(self, text: str, main: bool = False):
        super().__init__(text)
        self._main = main
        font = QFont(self.font())
        font.setPixelSize(15)
        font.setWeight(QFont.Weight.DemiBold)
        self.setFont(font)
        self.setFixedHeight(50 if main else 46)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)  # it's drawn again when the mouse comes and goes

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box, lit = QRectF(self.rect()).adjusted(0, 2, 0, -2), self.underMouse() and not self.isDown()
        painter.setPen(Qt.PenStyle.NoPen)
        if self._main:
            painter.setBrush(QColor("#5c4fc0"))  # its lower edge, in the shade
            painter.drawRoundedRect(box, 14, 14)
            painter.setBrush(QColor("#e6e2ff"))  # its upper one, in the light
            painter.drawRoundedRect(box.adjusted(0, 0, 0, -2), 14, 13)
            face = box.adjusted(0, 1, 0, -2)
            painter.setBrush(down(face, "#cdc9ff", "#ada4ff", "#9a8bff") if lit else down(face, "#bebaff", "#9f93ff", ACCENT))
            painter.drawRoundedRect(face, 14, 13)
        else:
            painter.setBrush(QColor(190, 180, 255, 34 if lit else 18))
            painter.drawRoundedRect(box, 14, 14)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(190, 180, 255, 72), 1))
            painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), 13.5, 13.5)
        if by_keyboard(self):
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(TEXT), 2))
            painter.drawRoundedRect(box.adjusted(1, 1, -1, -1), 13, 13)
        painter.setPen(QColor(ON_ACCENT if self._main else TEXT))
        painter.drawText(box.adjusted(0, 0, 0, -1), Qt.AlignmentFlag.AlignCenter, self.text())


class Tick(QCheckBox):
    """The site's checkbox."""

    def __init__(self, text: str):
        super().__init__(text)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def sizeHint(self) -> QSize:
        return QSize(WIDTH - 2 * MARGIN, 36)

    def hitButton(self, position) -> bool:
        return self.rect().contains(position)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(0, self.height() / 2 - 10, 20, 20)
        painter.setPen(QPen(QColor("#b1a4ff" if self.isChecked() else "#8584c4" if self.underMouse() else EDGE), 1))
        painter.setBrush(down(box, "#b8b0ff", ACCENT) if self.isChecked() else QColor(FIELD))
        painter.drawRoundedRect(box.adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)
        if self.isChecked():
            pen = QPen(QColor(ON_ACCENT), 2.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline([box.topLeft() + QPointF(x, y) for x, y in ((5.8, 10.4), (8.8, 13.4), (14.2, 6.8))])
        if by_keyboard(self):
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(TEXT), 2))
            painter.drawRoundedRect(box.adjusted(1, 1, -1, -1), 5, 5)
        font = self.font()
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(32, 0, self.width() - 32, self.height()), Qt.AlignmentFlag.AlignVCenter, self.text())


class Window(QWidget):
    """What the loader's windows look like: the logo, the landscape, and the main button's light."""

    main: Button

    def __init__(self):
        super().__init__()
        self.setObjectName("window")
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint
                            | Qt.WindowType.WindowMinimizeButtonHint | Qt.WindowType.MSWindowsFixedSizeDialogHint)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setStyleSheet(STYLE)
        self._scene = QPixmap(str(HERE / "login.png"))  # the logo, the landscape and the headlines, at twice the size: tools/make_login.py

    def _draw_scene(self, painter: QPainter) -> None:
        painter.drawPixmap(self.rect(), self._scene, QRect(0, 0, 2 * WIDTH, 2 * HEIGHT))

    def _label(self, name: str = "") -> QLabel:
        label = QLabel(objectName=name)
        label.setWordWrap(True)
        font = QFont(self.font())
        font.setPixelSize(14)
        label.setFont(font)
        return label

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if sys.platform == "win32":  # since Windows 11, the bar above it and its edge can have the site's colours too
            import ctypes

            for what, colour in ((34, "#34346a"), (35, BACKGROUND), (36, TEXT)):  # DWMWA_BORDER_COLOR, _CAPTION_COLOR, _TEXT_COLOR
                red, green, blue, _ = QColor(colour).getRgb()
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(int(self.winId())), what, ctypes.byref(ctypes.c_int(blue << 16 | green << 8 | red)), 4)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self._draw_scene(painter)
        if not self.main.isHidden():  # the light under it
            box = QRectF(self.main.geometry())
            painter.translate(box.center().x(), box.bottom() - 4)
            painter.scale(1, 0.16)
            light = QRadialGradient(QPointF(0, 0), box.width() / 2)
            for at, alpha in ((0, 120), (0.3, 96), (0.55, 46), (0.78, 13), (1, 0)):
                light.setColorAt(at, QColor(143, 125, 255, alpha))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(light)
            painter.drawEllipse(QPointF(0, 0), box.width() / 2, box.width() / 2)

    def bring_to_front(self) -> None:
        if MAC:
            app_macos.dark(int(self.winId()))
        self.showNormal()
        self.raise_()
        self.activateWindow()


class LoginWindow(Window):
    log_in = Signal()
    open_again = Signal()
    cancel = Signal()

    def __init__(self):
        super().__init__()
        self.title = Headline(self._scene)
        self.text, self.problem = self._label(), self._label("problem")
        self.main = Button("Log in with Discord", main=True)
        self.startup = Tick("Start with this computer")
        self.startup.setChecked(True)
        self.startup.setVisible(autostart.available())
        self.again = Button("Open the browser again")
        self.back = Button("Cancel")
        for button in (self.main, self.startup, self.again, self.back):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.main.clicked.connect(self.log_in)
        self.again.clicked.connect(self.open_again)
        self.back.clicked.connect(self.cancel)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(MARGIN, 92, MARGIN, 24)
        layout.setSpacing(0)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addSpacing(8)
        layout.addWidget(self.problem)
        layout.addSpacing(12)
        layout.addWidget(self.main)
        layout.addWidget(self.again)
        layout.addSpacing(10)
        layout.addWidget(self.startup)
        layout.addWidget(self.back)
        layout.addStretch()
        self.show_login()

    def show_login(self, problem: str = "") -> None:
        self._show(False, "Connect this computer",
                   "Your browser opens and you log in there. Everything else is on dawqol.com.", problem)

    def show_waiting(self) -> None:
        self._show(True, "Finish in your browser",
                   "Log in there, then click Connect. This window closes by itself.", "")

    def show_startup(self) -> None:
        """After a log out the tick shows what's set right now, because the next login sets what it shows."""
        if autostart.available():
            try:
                self.startup.setChecked(autostart.is_enabled())
            except OSError:
                log.exception("Could not look up starting with the computer")

    def _show(self, waiting: bool, title: str, text: str, problem: str) -> None:
        self.title.setText(title)
        self.text.setText(text)
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.main.setVisible(not waiting)
        self.startup.setVisible(not waiting and autostart.available())
        self.again.setVisible(waiting)
        self.back.setVisible(waiting)
        (self.again if waiting else self.main).setFocus()


class AllowWindow(Window):
    """For Macs: the steps in System Settings. It stays above that until it has worked."""

    CLOSES_AFTER = 6000  # ms, once it has
    TALL, CUT = 550, 200  # it's taller than the other one, with more of the night in the middle

    def __init__(self):
        super().__init__()
        self.setFixedSize(WIDTH, self.TALL)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.title = Headline(QPixmap(str(HERE / "login-mac.png")))
        self.title.PLACES = allow.HEADLINES
        self.text = self._label()
        self.steps = [(self._label("number"), self._label()) for _ in range(allow.MOST_STEPS)]
        self.main, self.later = Button("Open System Settings", main=True), Button("Later")
        self.later.clicked.connect(self.hide)
        for button in (self.main, self.later):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._closing = QTimer(self, singleShot=True, interval=self.CLOSES_AFTER)
        self._closing.timeout.connect(self.hide)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(MARGIN, 84, MARGIN, 18)
        layout.setSpacing(0)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addSpacing(10)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(1, 1)
        for row, (number, step) in enumerate(self.steps):
            number.setText(str(row + 1))
            grid.addWidget(number, row, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(step, row, 1)
        layout.addLayout(grid)
        layout.addSpacing(16)
        layout.addWidget(self.main)
        layout.addSpacing(8)
        layout.addWidget(self.later)
        layout.addStretch()

    def _draw_scene(self, painter: QPainter) -> None:
        for top, there, high in ((0, 0, self.CUT), (self.CUT + self.TALL - HEIGHT, self.CUT, HEIGHT - self.CUT)):
            painter.drawPixmap(QRect(0, top, WIDTH, high), self._scene, QRect(0, 2 * there, 2 * WIDTH, 2 * high))

    def tell(self, words: allow.Help) -> None:
        self.title.setText(words.title)
        self.text.setText(words.why)
        for row, (number, step) in enumerate(self.steps):
            text = words.steps[row] if row < len(words.steps) else ""
            step.setText(text)
            number.setVisible(bool(text))
            step.setVisible(bool(text))
        self.main.setVisible(bool(words.steps))
        self.later.setText("Later" if words.steps else "Close")
        self._closing.stop() if words.steps else self._closing.start()
        self.update()

    def step_aside(self) -> None:
        """To the left, because the switches in System Settings are on its right."""
        screen = self.screen().availableGeometry()
        self.move(screen.left() + 20, screen.top() + max(0, (screen.height() - self.frameGeometry().height()) // 2))


class Permission(QObject):
    """For Macs: how much their owner lets dawqol see and do in other apps, and the window that helps with it."""

    changed = Signal()
    again = Signal()  # it's different now, but only a program that starts now hears of it
    _asked = Signal(bool)
    _heard = Signal(str)
    _used = Signal()
    SECONDS, SOON = 10, 1  # between two looks. The second while the window is open
    AFRESH, LATER, PATIENT = 4, 60, 180  # how many of those looks are between two by another process: at first, and once the window has been open for PATIENT
    REMIND = 60  # and between two times that we put ourselves up for the list. macOS drops us from it after some minutes

    def __init__(self):
        super().__init__()
        self.has = mac.allowed()
        self._uses_keys = self._wants_keys = False  # whether there are shortcuts, and whether somebody asked about them
        self.window = AllowWindow()
        self.window.main.clicked.connect(self._open_settings)
        self._asked.connect(self._answer, Qt.ConnectionType.QueuedConnection)
        self._heard.connect(self._hear, Qt.ConnectionType.QueuedConnection)
        self._used.connect(self._use, Qt.ConnectionType.QueuedConnection)
        self._less = self._asking = False
        self._looks = self._other = 0
        self._changes, self._unsure = mac.Changes(), 0  # how often another process has to be asked, because somebody changed what apps may do
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._look)
        self._timer.start(self.SECONDS * 1000)

    # Called from other threads

    def use(self, config: Optional[Config]) -> None:
        uses = bool(config and config.shortcuts_on and any(config.shortcuts.values()))
        if uses != self._uses_keys:  # which may need more than before: the menu says so
            self._uses_keys = uses
            self._used.emit()

    def ask(self, keys: bool) -> None:
        """Somebody wants to know it on dawqol.com, about shortcuts or about the rest."""
        self._asked.emit(keys)

    # The window's own thread

    @property
    def enough(self) -> bool:
        return allow.enough(self.has, self._uses_keys)

    def _use(self) -> None:
        if self.window.isVisible():
            self._tell()
        self.changed.emit()

    def _answer(self, keys: bool) -> None:
        self._wants_keys = keys
        self.help(anyway=True)

    def help(self, anyway: bool = False) -> None:
        """Shows what there's to do. anyway: also when that's nothing."""
        if self.enough and not anyway:
            return
        self._looks = self._other = 0
        self._tell()
        self.window.bring_to_front()
        self._timer.start(self.SOON * 1000)

    def _tell(self) -> None:
        daws = [spec.name for spec in reversed(DAWS) if mac.installed(spec.bundle)]
        self.window.tell(allow.help_for(mac_version(), self.has, self._uses_keys or self._wants_keys, daws))

    def _open_settings(self) -> None:
        self._looks = 0  # so that the other process looks often again: after a break that would take minutes
        mac.ask_to_allow()
        QDesktopServices.openUrl(QUrl(mac.SETTINGS))
        self.window.step_aside()

    def _look(self) -> None:
        if self._changes.any():
            self._unsure, self._other = 2, 0
        ask = self._unsure > 0
        if not self.window.isVisible():
            self._wants_keys = False
            self._timer.start(self.SECONDS * 1000)
        else:
            self._looks += 1
            ask = ask or self._looks % (self.AFRESH if self._looks <= self.PATIENT else self.LATER) == 0  # each of those costs a Python of its own
            if self._looks % self.REMIND == 0 and mac_version() >= allow.CHOICE:
                mac.ask_to_allow()
        self._note(mac.allowed())
        if ask and not self._asking:
            self._asking, self._unsure = True, max(0, self._unsure - 1)
            threading.Thread(target=lambda: self._heard.emit(mac.allowed_afresh()), name="allowed", daemon=True).start()

    def _note(self, has: str) -> None:
        less = allow.LEVELS.index(has) < allow.LEVELS.index(self.has)
        if less and not self._less:  # macOS also says that for a moment when it has just started, so it has to say it twice
            self._less = True
            return
        self._less = False
        if has != self.has:
            log.info("This Mac allows dawqol %s now", has or "nothing")
            self.has = has
            if self.window.isVisible():
                self._tell()
            self.changed.emit()

    def _hear(self, has: str) -> None:
        """What another process was told. When that's something else than what this one hears, twice in a row, this one will never hear of it."""
        self._asking = False
        self._other = self._other + 1 if has in allow.LEVELS and has != self.has else 0
        if self._other == 2:
            self.again.emit()


class Picker(QObject):
    """The window for picking a folder, for the File manager and the Cleaner. The website can ask for it, but only this window decides which
    folder dawqol gets."""

    CLOSES_AFTER = 5 * 60 * 1000  # ms: nobody is there
    _asked = Signal(str, object)
    _dropped = Signal()

    def __init__(self):
        super().__init__()
        self._dialog: Optional[QFileDialog] = None
        self._asked.connect(self._open, Qt.ConnectionType.QueuedConnection)
        self._dropped.connect(self._close, Qt.ConnectionType.QueuedConnection)

    # Called from other threads

    def pick(self, title: str, done: Callable[[str], None]) -> None:
        self._asked.emit(title, done)

    def close(self) -> None:
        self._dropped.emit()

    # The window's own thread

    def _open(self, title: str, done: Callable[[str], None]) -> None:
        self._close()
        try:
            self._show(title, done)
        except Exception:
            log.exception("The window for picking a folder didn't open")
            done("")  # the page doesn't wait for it then

    def _show(self, title: str, done: Callable[[str], None]) -> None:
        before = 0
        if MAC:  # an app in the menu bar is never the one in front, and its window would open behind the browser
            try:
                before = mac.front()
                app_macos.come_forward()
            except Exception:
                log.exception("The window for picking a folder can't come to the front")
        else:
            come_forward()
        # In case Windows doesn't let it past the browser after all: its own windows can't be told to stay on top, but they do
        # when the one they belong to does. This one, which nobody sees
        front = QWidget(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint) if sys.platform == "win32" else None
        if front:
            front.setWindowOpacity(0)
            front.resize(1, 1)
            front.move(QGuiApplication.primaryScreen().availableGeometry().center())
            front.show()
        dialog = self._dialog = QFileDialog(front, title, str(Path.home() / "Music"))
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)

        def finished(result: int) -> None:
            if self._dialog is dialog:
                self._dialog = None
            picked = dialog.selectedFiles() if result else []
            (front or dialog).deleteLater()
            if MAC and not any(isinstance(each, LoginWindow) and each.isVisible() for each in QApplication.topLevelWidgets()):  # after a log out that one is in front
                try:
                    mac.give_back(before)  # the browser, whose page goes on by itself now
                except Exception:
                    log.exception("The app from before can't come to the front again")
            done(picked[0] if picked else "")

        dialog.finished.connect(finished)
        QTimer.singleShot(self.CLOSES_AFTER, dialog, dialog.reject)
        dialog.open()
        dialog.raise_()
        dialog.activateWindow()

    def _close(self) -> None:
        if self._dialog:
            self._dialog.reject()


SERVER_GONE = {QLocalSocket.LocalSocketError.ServerNotFoundError}  # no pipe there at all, not just a busy one
if MAC:
    from .backends import app_macos, mac

    SERVER_GONE.add(QLocalSocket.LocalSocketError.ConnectionRefusedError)  # a file there is what a loader leaves behind that was ended by force


NEWEST = "9999"  # a version that every loader makes way for
RUNNING = "running"  # on a Mac, the file that a loader holds locked while it runs


def with_monitor_keys(config: Optional[Config], keys: Dict[str, str]) -> Optional[Config]:
    """The settings for the loader's keys, with Audio Monitor's own ones in them (config.py)."""
    return replace(config, monitor_shortcuts=dict(keys)) if config else None


def _still_there() -> bool:
    """On a Mac: whether a loader runs, busy or not. Each one holds a lock while it runs, and macOS takes that away when it ends, however."""
    return system.held_elsewhere(str(data_dir() / RUNNING))


TURN_SECONDS = 5  # how long one waits for its turn on Windows, then it goes on without. A claim takes 3 s, or until the running loader has quit


@contextmanager
def _in_turn(name: str) -> Iterator[None]:
    """Two loaders that start at the same moment would find nobody, and both would run: Windows lets both have the same name too."""
    if not MAC:
        if sys.platform != "win32":
            yield
            return
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.CreateMutexW.restype, kernel.CreateMutexW.argtypes = wintypes.HANDLE, [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        mutex = kernel.CreateMutexW(None, False, f"Local\\{name}")
        mine = mutex and kernel.WaitForSingleObject(mutex, int(TURN_SECONDS * 1000)) in (0, 0x80)  # 0x80: the one before ended without letting it go
        try:
            yield
        finally:
            if mine:
                kernel.ReleaseMutex(mutex)
            if mutex:
                kernel.CloseHandle(mutex)
        return
    import fcntl

    data_dir().mkdir(parents=True, exist_ok=True)
    with open(data_dir() / "turn", "w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def _one_at_a_time(claim: Callable[..., bool]) -> Callable[..., bool]:
    @functools.wraps(claim)
    def in_turn(self, *given, **how) -> bool:
        with _in_turn(self._name):
            return claim(self, *given, **how)
    return in_turn


class _Door(QLocalServer):
    """Makes the socket for each connection here. PySide finds one that Qt has made (nextPendingConnection) by its address, and now and
    then it still knows an older one there: nobody would answer the new one then."""

    came = Signal(object)

    def incomingConnection(self, handle: int) -> None:
        socket = QLocalSocket(self)
        socket.setSocketDescriptor(handle)
        self.came.emit(socket)


class SingleInstance(QObject):
    """Only one loader runs. Opening it again reaches the running one, and a newer one takes over."""

    opened = Signal()
    replaced = Signal()

    def __init__(self, name: str = "", version: str = __version__):
        super().__init__()
        # On a Mac it's a file. The usual place for those is cleared out every few days, also while the loader still runs
        self._name = name or (str(data_dir() / "loader") if MAC else f"dawqol-loader-{getpass.getuser()}")
        self._version = version
        self._running = None  # on a Mac: the file that this loader holds locked while it runs (_still_there)
        self._server = _Door(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.came.connect(self._on_connection)

    @_one_at_a_time
    def claim(self, background: bool, wait_silent: bool = False, anyway: bool = False) -> bool:
        """Whether this one may run. When another runs already: not before that has closed, and that's only asked of an
        older one, or anyway. wait_silent: also waits for one that doesn't answer (uninstalling)."""
        until = time.monotonic() + TAKE_OVER_SECONDS
        while True:
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            connected = socket.waitForConnected(500)
            if connected or (not _still_there() if MAC else sys.platform != "win32" or socket.error() in SERVER_GONE):
                break
            if not wait_silent or time.monotonic() > until:  # one is there, but busy: see _wait_until_gone
                return False
            time.sleep(0.25)
        if connected:
            socket.write(json.dumps({"version": NEWEST if anyway else self._version, "open": not background}).encode())
            socket.waitForBytesWritten(500)
            answered = socket.bytesAvailable() > 0 or socket.waitForReadyRead(2000)  # it can be there already, and then nothing more comes
            if answered and bytes(socket.readAll().data()) != b"take over":
                return False  # it runs on, and shows its window when asked to
            if not answered and not wait_silent:  # it's busy starting or quitting (Telegram.stop() can take minutes), or uninstalling
                return False
            socket.disconnectFromServer()
            if not self._wait_until_gone():
                return False
        QLocalServer.removeServer(self._name)  # left behind by a crash on macOS
        if not self._server.listen(self._name):
            return False
        if MAC:
            self._running = system.hold(str(data_dir() / RUNNING))
        return True

    def release(self) -> None:
        self._server.close()
        if self._running:  # only now: Qt deletes the socket by its name, and the next loader makes its own once this is let go
            self._running.close()
            self._running = None

    def _wait_until_gone(self) -> bool:
        until = time.monotonic() + TAKE_OVER_SECONDS
        while time.monotonic() < until:
            time.sleep(0.25)
            if MAC:  # its socket can't tell: once 50 connections wait at a loader that's busy quitting, macOS refuses the next ones
                if not _still_there():
                    return True
                continue
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            if not socket.waitForConnected(200):
                if socket.error() in SERVER_GONE:
                    return True
                continue  # there, but busy: while its main thread is quitting, nobody takes the connections on Windows' pipe
            socket.abort()
        return False

    def _on_connection(self, socket: QLocalSocket) -> None:
        socket.readyRead.connect(lambda: self._on_message(socket))
        socket.disconnected.connect(socket.deleteLater)

    def _on_message(self, socket: QLocalSocket) -> None:
        try:
            message = json.loads(bytes(socket.readAll().data()))
            newer, wants_open = install.is_older(self._version, str(message["version"])), message["open"] is True
        except (ValueError, KeyError, TypeError):
            return
        socket.write(b"take over" if newer else b"running")
        socket.flush()
        if newer:
            self.replaced.emit()
        elif wants_open:
            self.opened.emit()


class Loader(QObject):
    """Ties the login, the live connection, the DAW detection and the tray icon together."""

    _login_done = Signal(object, str)
    _link_changed = Signal(object)
    _told = Signal(str, str)

    def __init__(self, app: QApplication, has_tray: bool):
        super().__init__()
        self._app = app
        self._login: Optional[Login] = None
        self._link: Optional[Link] = None
        self._link_state = LinkState("logged out")
        self.window = LoginWindow()
        self.window.log_in.connect(self.start_login)
        self.window.open_again.connect(self._open_login_page)
        self.window.cancel.connect(self._cancel_login)
        self._login_done.connect(self._finish_login, Qt.ConnectionType.QueuedConnection)
        self._link_changed.connect(self._show_link, Qt.ConnectionType.QueuedConnection)
        self._told.connect(self._say, Qt.ConnectionType.QueuedConnection)
        windows = get_window_lister()
        self.monitor = MonitorHost(plugin=None if MAC else Plugin(say=self._told.emit), ffmpeg=lambda: self.downloads.ffmpeg() if self.downloads else None)
        self.engine = Engine(None, DiscordPresence(), windows, self._report, on_windows=self.monitor.on_windows)
        self.keys = get_shortcut_keys()
        self._keys_lock = threading.Lock()  # the link's thread and Qt's both give the keys their settings
        self._keys_config: Optional[Config] = None  # the settings the keys had last, and Audio Monitor's own keys, from the host
        self._monitor_keys: Dict[str, str] = {}
        if self.keys:
            self.keys.on_action = lambda does: self.monitor.command({"do": "key", "what": does.partition("-")[2]})  # on the keys' thread
        self.monitor.on_shortcuts = self._take_monitor_keys
        live = get_live()
        self.skins = Skins(live) if live else None
        self._token = ""
        fl = get_fl()
        self.fl_skins = FlSkins(fl, lambda wanted: download(self._token, wanted)) if fl else None
        self.downloads = Downloads() if sys.platform in ("win32", "darwin") else None  # there are no helper programs for others
        self.telegram = Telegram()
        self.picker = Picker()
        self.folders = Folders(self.picker.pick, self.picker.close, songs=self.downloads)
        self.folders.on_render, self.folders.checked = self.monitor.rendered, self.monitor.checked  # Audio Monitor's Export check
        self.monitor.on_checked = self.folders.measured
        self.cleaner = Cleaner(self.picker.pick, self.picker.close, self.folders.known, open_daws=lambda: [daw.spec.name for daw in find_daws(windows())], say=self._told.emit,
                               came_in=self.folders.came_in)
        self.permission = Permission() if MAC else None
        if self.permission:
            self.permission.changed.connect(self._show_permission)
            self.permission.again.connect(self.start_again)
        self._just_connected = False
        self._leaving: List[tuple] = []  # (thread, link) of each Log out whose Telegram leave may still run
        self.tray = self._make_tray() if has_tray else None
        self.catcher = Catcher(windows)  # Catch plugin: it looks only when a page asks
        self.installs = Installs()  # Your DAWs: every FL Studio and Live here, for dawqol.com
        self.engine.add_watcher(self.installs.on_windows)
        self.stats = Stats()  # the DAW stats for the profile, once dawqol.com's welcome says so
        self.engine.add_watcher(self.stats.see)
        self.folders.on_render = fan_out(self.folders.on_render, self.stats.rendered)  # a new render counts for Live

    def start(self, background: bool) -> None:
        self.engine.start()
        for helper in filter(None, (self.keys, self.skins, self.fl_skins, self.downloads, self.folders, self.cleaner, self.telegram, self.monitor, self.installs)):
            helper.start()
        token = load_login()
        # Somebody logged out here before. A login that's there but can't be used came along from another computer.
        if not token and os.path.exists(config_path()) and not os.path.exists(config_path().with_name("login")):
            self.window.show_startup()
        if token:
            self._connect(token)
            if not background:
                self.open_site()
        elif not background or not self.tray:
            self.window.bring_to_front()

    def stop(self) -> None:
        if self._login:
            self._login.cancel()
        if self._link:
            self._link.stop()
        self._finish_leaving()
        for helper in filter(None, (self.keys, self.skins, self.fl_skins, self.downloads, self.folders, self.cleaner, self.telegram, self.monitor, self.installs)):
            helper.stop()
        self.engine.stop()
        self.stats.stop()

    def hand_over(self) -> None:
        """A newer version takes over. It goes on with the Downloader's list."""
        if self.downloads:
            self.downloads.handing_over = True
        if MAC:
            try:
                autostart.refresh()  # a login item that somebody took out meanwhile: only this version can tell, the next one would put it back
            except OSError as error:
                log.warning("Could not look at the login item (%s)", error)

    def start_again(self) -> None:
        self._open_another(install.AGAIN_FLAG, background=True)

    def _open_another(self, *flags: str, background: bool = False) -> bool:
        """On a Mac another dawqol does some things, beside this one or after it. macOS doesn't open it when somebody has moved the app since this one started."""
        try:
            install.launch(background=background, flags=flags)
        except OSError as error:
            log.warning("Could not open another dawqol (%s)", error)
            self._say("That didn’t work", "Your Mac didn’t open dawqol again. Quit it in the menu bar, open it yourself, then try once more.")
            return False
        return True

    def _finish_leaving(self) -> None:
        """Quitting just after Log out: the Telegram leave gets a few seconds more. Then this computer's dawqol login
        ends anyway, or dawqol.com would keep a computer that never comes back."""
        until = time.monotonic() + QUIT_SECONDS
        for thread, link in self._leaving:
            thread.join(max(0.0, until - time.monotonic()))
            if link and thread.is_alive():  # also when it's ending the login just now: this waits for that
                link.stop(log_out=True)
        self._leaving.clear()

    def open(self) -> None:
        """What a click on the tray icon or opening the loader again does."""
        if self._link:
            self.open_site()
        else:
            self.window.bring_to_front()

    def open_site(self) -> None:
        QDesktopServices.openUrl(QUrl(f"{SITE}/app"))

    # Login

    def start_login(self) -> None:
        if self._login:
            self._login.cancel()
        try:
            self._login = login = Login(lambda token, problem: self._login_done.emit((login, token), problem))
        except OSError:
            log.exception("Could not listen for the login")
            self.window.show_login("This computer blocked the login. Restart it and try again.")
            return
        login.start()
        self.window.show_waiting()
        self._open_login_page()

    def _open_login_page(self) -> None:
        if self._login:
            QDesktopServices.openUrl(QUrl(self._login.url))

    def _cancel_login(self) -> None:
        if self._login:
            self._login.cancel()
            self._login = None
        self.window.show_login()

    def _finish_login(self, result, problem: str) -> None:
        login, token = result
        if login is not self._login:
            return  # an earlier attempt that was cancelled
        self._login = None
        self.window.show_login(problem)
        if not token:
            return
        try:
            forget_config()  # before the login, or a start after a crash would take somebody else's settings for this person's
        except OSError:
            log.exception("Could not forget the settings of whoever used this computer before")
        try:
            save_login(token)
        except OSError:
            log.exception("Could not save the login, it only lasts until the loader closes")
        if autostart.available():
            try:
                autostart.set_enabled(self.window.startup.isChecked())
            except OSError:
                log.exception("Could not change starting with the computer")
        self.window.hide()
        self._just_connected = True
        self._connect(token, new=True)
        self._say("This computer is connected", f"The loader keeps running {'up' if MAC else 'down'} here. Change everything on dawqol.com.")

    def log_out(self) -> None:
        link, self._link, token = self._link, None, self._token
        forget_login()
        self._configure(None)
        if link:
            link.hand_over()

        def leave():  # telling Telegram and the server can take a moment
            # Telegram's login goes with this computer's dawqol login. What dawqol put on Telegram's schedule is
            # taken back first, while the dawqol login still works: a look that's running stops at its next upload
            # part for that. Only then does the dawqol login end.
            try:
                self.telegram.leave(token, wait=LEAVE_SECONDS)
            finally:
                if link:
                    link.stop(log_out=True)

        thread = threading.Thread(target=leave, daemon=True)
        self._leaving = [entry for entry in self._leaving if entry[0].is_alive()] + [(thread, link)]
        thread.start()
        self._link_state = LinkState("logged out")
        self._refresh_tray()
        self.window.show_startup()
        self.window.show_login()
        self.window.bring_to_front()

    # Live connection

    def _connect(self, token: str, new: bool = False) -> None:
        """new: somebody has just logged in, so the settings that this computer has can be another person's."""
        self._token = token
        saved = None if new else load_config(otherwise=None)
        config = saved or Config()
        self._configure(config, known=saved is not None)
        self._link = link = Link(
            token, config, autostart,
            on_config=lambda config: self._apply(link, config),
            on_state=lambda state: self._link_changed.emit((link, state)),
            updater=Updater(token, lambda: self.cleaner.busy or self.folders.busy or self.monitor.busy),
            keys=self.keys,
            skins=self.skins,
            fl_skins=self.fl_skins,
            telegram=self.telegram,
            downloads=self.downloads,
            folders=self.folders,
            cleaner=self.cleaner,
            permission=self.permission,
            monitor=self.monitor,
            catcher=self.catcher,
            installs=self.installs,
            stats=self.stats,
        )
        self.telegram.use(token)
        self._link_state = LinkState("connecting")
        self._refresh_tray()
        link.start()
        link.report(self.engine.state)
        if not new:
            self.stats.resume()  # what this computer counted before goes on, also while dawqol.com can't be reached

    def _configure(self, config: Optional[Config], known: bool = True) -> None:
        """known: whether that's what this person has set. Nothing goes to Discord until it is."""
        self.engine.configure(config if known else None)
        if self.permission:
            self.permission.use(config)
        if self.keys:
            with self._keys_lock:
                self._keys_config = config
                self.keys.configure(with_monitor_keys(config, self._monitor_keys))
        for helper in filter(None, (self.skins, self.fl_skins, self.monitor)):
            helper.rest(config is None)
        self.monitor.configure(config)  # whether Recents may name a project
        if self.downloads and config is None:
            self.downloads.clear()
        if config is None:
            self.folders.use(None)
            self.cleaner.use(None)
            self.stats.forget()  # logged out, also by dawqol.com: nothing that it counted stays here
        self.catcher.configure(config)
        self.stats.configure(config)

    def _take_monitor_keys(self, keys: Dict[str, str]) -> None:
        """Audio Monitor's own keys are others now: the host says so on Qt's thread."""
        if self.keys:
            with self._keys_lock:
                self._monitor_keys = keys
                self.keys.configure(with_monitor_keys(self._keys_config, keys))

    def _apply(self, link: Link, config: Optional[Config]) -> None:
        """Runs on the link's thread."""
        if link is not self._link:
            return
        self._configure(config)
        if config:
            try:
                save_config(config)
            except OSError:
                log.exception("Could not save the settings")

    def _report(self, state: EngineState) -> None:
        """Runs on the engine's thread."""
        link = self._link
        if link:
            link.report(state)

    def _show_link(self, change) -> None:
        link, state = change
        if link is not self._link:
            return
        self._link_state = state
        if state.kind == "logged out":  # removed on the website
            self._link = None
            forget_login()
            self.telegram.use("")
            self.window.show_startup()
            self._say("Logged out", "This computer was removed on dawqol.com. Click here to log in again.")
        if state.kind == "online" and self._just_connected:  # its settings are here now, and with them whether there are shortcuts
            self._just_connected = False
            if self.permission:
                self.permission.help()
        self._refresh_tray()

    def _show_permission(self) -> None:
        self._refresh_tray()
        if self._link:
            self._link.report(self.engine.state)

    # Tray

    def _make_tray(self) -> QSystemTrayIcon:
        self._menu = menu = QMenu()  # on macOS it's drawn by the system
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)  # around its corners
        menu.setStyleSheet(MENU)
        self._status = QAction(menu)
        self._status.setEnabled(False)
        site = QAction("Open dawqol.com", menu)
        site.triggered.connect(self.open_site)
        self._account = QAction(menu)
        self._account.triggered.connect(lambda: self.log_out() if self._link else self.window.bring_to_front())
        leave = QAction("Quit", menu)
        leave.triggered.connect(self._app.quit)
        menu.addAction(self._status)
        menu.addAction(site)
        self._allow = QAction(menu)
        if self.permission:
            self._allow.triggered.connect(self.permission.help)
            menu.addAction(self._allow)
        menu.addSeparator()
        menu.addAction(self._account)
        if MAC and install.settled():  # Windows has a list for that, a Mac hasn't
            report = QAction("Write a report about this Mac…", menu)
            report.triggered.connect(self._write_report)
            menu.addAction(report)
            remove = QAction("Uninstall dawqol…", menu)
            remove.triggered.connect(self._uninstall)
            menu.addAction(remove)
        menu.addAction(leave)

        icon = self._app.windowIcon()
        if MAC:  # one that macOS colours to fit the bar
            icon = QIcon(str(HERE / "menubar.png"))
            icon.addPixmap(QPixmap(str(HERE / "menubar.png")).scaled(18, 18, mode=Qt.TransformationMode.SmoothTransformation))
            icon.setIsMask(True)
        tray = QSystemTrayIcon(icon, self._app)
        tray.setContextMenu(menu)
        tray.messageClicked.connect(self.open)
        tray.activated.connect(
            lambda reason: reason == QSystemTrayIcon.ActivationReason.Trigger
            and sys.platform != "darwin"  # there a click opens the menu
            and self.open()
        )
        self.tray = tray
        self._refresh_tray()
        tray.show()
        return tray

    def _refresh_tray(self) -> None:
        if not self.tray:
            return
        state = self._link_state
        text = {
            "online": f"Connected as {state.name}",
            "connecting": "Connecting to dawqol.com",
            "offline": "Offline, waiting for your settings" if self.engine.resting else "Offline, using your last settings",
            "waitlist": "Waiting for beta access",
        }.get(state.kind, "Not logged in")
        self._status.setText(text)
        self._account.setText("Log out of this computer" if self._link else "Log in with Discord")
        self.tray.setToolTip(f"{APP_NAME}: {text}")
        if self.permission:
            self._allow.setText(f"{allow.PRESS if self.permission.has else allow.SEE}…")
            self._allow.setVisible(bool(self._link) and not self.permission.enough)

    def _say(self, title: str, text: str) -> None:
        if self.tray and MAC:  # it puts the app's icon there itself
            self.tray.showMessage(title, text, QSystemTrayIcon.MessageIcon.NoIcon, 6000)
        elif self.tray:
            self.tray.showMessage(title, text, self._app.windowIcon(), 6000)

    def _write_report(self) -> None:
        """For when something doesn't work on somebody's Mac (backends/report_macos.py). It runs beside the loader."""
        if self._open_another("--report"):
            self._say("dawqol is writing a report", "Use FL Studio or Live as always for three minutes. Then the report opens, for you to send to whoever helps you.")

    def _uninstall(self) -> None:
        """Another one does it, as on Windows. This one here quits when that asks for it."""
        app_macos.come_forward()
        box = QMessageBox(QMessageBox.Icon.NoIcon, APP_NAME, "Uninstall dawqol?")
        if install.on_a_mac.may_go():
            box.setInformativeText("It logs this Mac out of dawqol.com and Telegram and goes to the Trash. Your folders and files stay as they are.")
        else:
            box.setInformativeText("It logs this Mac out of dawqol.com and Telegram. The app stays in Applications, because others may use it too: put it in the Trash yourself if nobody does. Your folders and files stay as they are.")
        yes = box.addButton("Uninstall", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is yes:
            self._open_another(install.UNINSTALL_FLAG)


def run_app(background: bool = False, again: bool = False) -> int:
    told = app_macos.begin() if MAC else None
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setWindowIcon(QIcon(str(HERE / ("icon.ico" if sys.platform == "win32" else "icon.png"))))
    app.setQuitOnLastWindowClosed(False)
    if told:
        until = time.monotonic() + 2
        while not told.launched and time.monotonic() < until:  # that's when macOS says how the app was started
            app.processEvents()
            time.sleep(0.01)
        QTimer.singleShot(3000, app_macos.begun)
        background = background or told.at_login or autostart.available() and autostart.is_enabled() and app_macos.just_logged_in()
        awake = app_macos.stay_awake()  # noqa: F841, it ends when nobody has it any more
    else:
        app.styleHints().setColorScheme(Qt.ColorScheme.Dark)

    instance = SingleInstance()
    if not instance.claim(background, anyway=again):
        return 0
    if install.settled() and MAC:
        install.clean_up()  # now, before anything is fetched: a Mac deletes files that are in use, so 20 s later it could be the next update
    elif install.settled():
        QTimer.singleShot(20_000, install.clean_up)
    elif install.available() and install.move_in():
        instance.release()
        install.launch(background=background)
        return 0
    try:
        autostart.refresh()
    except OSError:
        log.exception("Could not refresh the startup entry")

    has_tray = QSystemTrayIcon.isSystemTrayAvailable()
    loader = Loader(app, has_tray)
    instance.opened.connect(loader.open)
    instance.replaced.connect(loader.hand_over)
    instance.replaced.connect(app.quit)

    def end() -> None:
        loader.stop()
        instance.release()

    if told:
        def end_now() -> None:
            end()
            logging.shutdown()
            os._exit(0)  # what macOS and Qt would still do can crash, and somebody who's logging out sees that

        told.on_open = lambda: QTimer.singleShot(0, loader.open)
        told.on_quit = end_now
    else:
        app.aboutToQuit.connect(end)
    loader.start(background)
    if again and loader.permission:  # that's why
        loader.permission.help(anyway=True)
    return app.exec()


def run_uninstall(quiet: bool = False) -> int:
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])  # noqa: F841, the connection below needs one
    install.clean_up_unpacked()  # first: what the running loader unpacked is still in use now, and it takes that away itself
    instance = SingleInstance()  # kept until all is removed, so that one that's opened meanwhile doesn't run
    if not instance.claim(background=True, wait_silent=True, anyway=True):  # closes the running loader
        log.warning("The running loader didn't close, so nothing was removed")  # two at once would share its files and logins
        if not quiet:
            warn(f"dawqol is still running and didn’t close. Quit it from the {'menu bar' if MAC else 'tray'}, then uninstall again.")
        return 1
    install.uninstall(quiet)
    return 0


def warn(text: str) -> None:
    """Says so in a box of the system's own: uninstalling has no window, and Installed apps doesn't show what went wrong."""
    if MAC:
        import subprocess

        subprocess.run(["/usr/bin/osascript", "-e", "on run words", "-e", "display alert (item 1 of words) message (item 2 of words)", "-e", "end run", APP_NAME, text], check=False)
    elif sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x30)  # MB_ICONWARNING
