"""The loader on screen: a tray icon, and one small window for logging in. The rest is on dawqol.com."""

from __future__ import annotations

import getpass
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import QCoreApplication, QObject, QPointF, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, __version__, autostart, install
from .backends import get_fl, get_live, get_shortcut_keys, get_window_lister
from .config import SITE, Config, config_path, forget_config, load_config, save_config
from .discord import DiscordPresence
from .engine import Engine, EngineState
from .keep import forget_login, load_login, save_login
from .link import Link, LinkState
from .login import Login
from .fl_skins import FlSkins, download
from .skins import Skins
from .telegram import STOP_SECONDS, Telegram
from .update import Updater

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
WIDTH, HEIGHT, MARGIN = 400, 450, 34
LEAVE_SECONDS = 300  # how long logging out waits for Telegram to take back what dawqol put on its schedule
QUIT_SECONDS = 5  # how long quitting waits for that before this computer's dawqol login ends anyway
# How long a newer loader waits for the running one to quit when it takes over: a message on its way to Telegram gets
# its result written first, and leaving logs out of Telegram (Telegram.stop()), or the next start would send it again.
# The rest is for the other helpers, and for ending the dawqol login of a Log out that's under way (_finish_leaving).
TAKE_OVER_SECONDS = QUIT_SECONDS + STOP_SECONDS + 25
BACKGROUND, TEXT, SOFT, ACCENT, ON_ACCENT = "#0b0b0a", "#f6f4ef", "#b4b0a7", "#ffb54a", "#14110b"
STYLE = f"""
QWidget#window {{ background: {BACKGROUND}; }}
QLabel {{ color: {SOFT}; background: transparent; }}
QLabel#title {{ color: {TEXT}; }}
QLabel#problem {{ color: #ff9d86; }}
QPushButton {{ border: 2px solid transparent; border-radius: 9px; font-size: 15px; font-weight: 600; }}
QPushButton#main {{ background: {ACCENT}; color: {ON_ACCENT}; min-height: 44px; }}
QPushButton#main:hover {{ background: #ffc570; }}
QPushButton#main:focus {{ border-color: {TEXT}; }}
QPushButton#quiet {{ background: #262522; color: {TEXT}; min-height: 38px; }}
QPushButton#quiet:hover {{ background: #34322d; }}
QPushButton#quiet:focus {{ border-color: {TEXT}; }}
"""


class Tick(QCheckBox):
    """A checkbox in the colours of the site."""

    def sizeHint(self) -> QSize:
        return QSize(WIDTH - 2 * MARGIN, 32)

    def hitButton(self, position) -> bool:
        return self.rect().contains(position)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(1, self.height() / 2 - 9, 18, 18)
        painter.setPen(QPen(QColor(TEXT if self.hasFocus() else ACCENT if self.isChecked() else "#6b675f"), 1.6))
        painter.setBrush(QColor(ACCENT) if self.isChecked() else Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(box, 5, 5)
        if self.isChecked():
            pen = QPen(QColor(ON_ACCENT), 2.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline([box.topLeft() + QPointF(x, y) for x, y in ((5, 9.5), (8, 12.5), (13.2, 6))])
        font = self.font()
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor(TEXT))
        painter.drawText(QRectF(30, 0, self.width() - 30, self.height()), Qt.AlignmentFlag.AlignVCenter, self.text())


class LoginWindow(QWidget):
    log_in = Signal()
    open_again = Signal()
    cancel = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("window")
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint
                            | Qt.WindowType.WindowMinimizeButtonHint | Qt.WindowType.MSWindowsFixedSizeDialogHint)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setStyleSheet(STYLE)
        self._scene = QPixmap(str(HERE / "login.png"))  # the logo and the landscape, at twice the size

        self.title = QLabel(objectName="title")
        font = QFont(self.font())
        font.setPixelSize(25)
        font.setWeight(QFont.Weight.Bold)
        self.title.setFont(font)
        self.text = QLabel()
        self.problem = QLabel(objectName="problem")
        for label in (self.text, self.problem):
            label.setWordWrap(True)
            font = QFont(self.font())
            font.setPixelSize(14)
            label.setFont(font)
        self.main = QPushButton("Log in with Discord", objectName="main")
        self.startup = Tick("Start with this computer")
        self.startup.setChecked(True)
        self.startup.setVisible(autostart.available())
        self.again = QPushButton("Open the browser again", objectName="quiet")
        self.back = QPushButton("Cancel", objectName="quiet")
        for button in (self.main, self.startup, self.again, self.back):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.main.clicked.connect(self.log_in)
        self.again.clicked.connect(self.open_again)
        self.back.clicked.connect(self.cancel)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(MARGIN, 98, MARGIN, 24)
        layout.setSpacing(0)
        layout.addWidget(self.title)
        layout.addSpacing(8)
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

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(self.rect(), self._scene)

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

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()


SERVER_GONE = QLocalSocket.LocalSocketError.ServerNotFoundError  # no pipe there at all, not just a busy one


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

    def __init__(self, name: str = f"dawqol-loader-{getpass.getuser()}", version: str = __version__):
        super().__init__()
        self._name = name
        self._version = version
        self._server = _Door(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.came.connect(self._on_connection)

    def claim(self, background: bool, wait_silent: bool = False) -> bool:
        """Whether this one may run. When another runs already: not before that has closed, and that's only asked of an
        older one. wait_silent: also waits for one that doesn't answer (uninstalling)."""
        until = time.monotonic() + TAKE_OVER_SECONDS
        while True:
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            connected = socket.waitForConnected(500)
            if connected or sys.platform != "win32" or socket.error() == SERVER_GONE:
                break
            if not wait_silent or time.monotonic() > until:  # one is there, but busy: see _wait_until_gone
                return False
            time.sleep(0.25)
        if connected:
            socket.write(json.dumps({"version": self._version, "open": not background}).encode())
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
        return self._server.listen(self._name)

    def release(self) -> None:
        self._server.close()

    def _wait_until_gone(self) -> bool:
        until = time.monotonic() + TAKE_OVER_SECONDS
        while time.monotonic() < until:
            time.sleep(0.25)
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            if not socket.waitForConnected(200):
                if socket.error() == SERVER_GONE:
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
        self.engine = Engine(None, DiscordPresence(), get_window_lister(), self._report)
        self.keys = get_shortcut_keys()
        live = get_live()
        self.skins = Skins(live) if live else None
        self._token = ""
        fl = get_fl()
        self.fl_skins = FlSkins(fl, lambda wanted: download(self._token, wanted)) if fl else None
        self.telegram = Telegram()
        self._leaving: List[tuple] = []  # (thread, link) of each Log out whose Telegram leave may still run
        self.tray = self._make_tray() if has_tray else None

    def start(self, background: bool) -> None:
        self.engine.start()
        for helper in filter(None, (self.keys, self.skins, self.fl_skins, self.telegram)):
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
        for helper in filter(None, (self.keys, self.skins, self.fl_skins, self.telegram)):
            helper.stop()
        self.engine.stop()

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
        self._connect(token, new=True)
        self._say("This computer is connected", "The loader keeps running down here. Change everything on dawqol.com.")

    def log_out(self) -> None:
        link, self._link, token = self._link, None, self._token
        forget_login()
        self._configure(None)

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
            updater=Updater(token),
            keys=self.keys,
            skins=self.skins,
            fl_skins=self.fl_skins,
            telegram=self.telegram,
        )
        self.telegram.use(token)
        self._link_state = LinkState("connecting")
        self._refresh_tray()
        link.start()
        link.report(self.engine.state)

    def _configure(self, config: Optional[Config], known: bool = True) -> None:
        """known: whether that's what this person has set. Nothing goes to Discord until it is."""
        self.engine.configure(config if known else None)
        if self.keys:
            self.keys.configure(config)
        for helper in filter(None, (self.skins, self.fl_skins)):
            helper.rest(config is None)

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
        self._refresh_tray()

    # Tray

    def _make_tray(self) -> QSystemTrayIcon:
        self._menu = menu = QMenu()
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
        if sys.platform == "darwin":
            allow = QAction("Allow reading window titles", menu)
            allow.triggered.connect(lambda: QDesktopServices.openUrl(
                QUrl("x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")))
            menu.addAction(allow)
        menu.addSeparator()
        menu.addActions([self._account, leave])

        tray = QSystemTrayIcon(self._app.windowIcon(), self._app)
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

    def _say(self, title: str, text: str) -> None:
        if self.tray:
            self.tray.showMessage(title, text, self._app.windowIcon(), 6000)


def run_app(background: bool = False) -> int:
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setWindowIcon(QIcon(str(HERE / "icon.png")))
    app.setQuitOnLastWindowClosed(False)
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)

    instance = SingleInstance()
    if not instance.claim(background):
        return 0
    if install.settled():
        QTimer.singleShot(20_000, install.clean_up)
    elif install.available() and install.move_in():
        instance.release()
        install.launch(background=background)
        return 0
    try:
        autostart.refresh()
    except OSError:
        log.exception("Could not refresh the startup entry")
    if sys.platform == "darwin":
        from .backends.macos import request_permission

        request_permission()

    has_tray = QSystemTrayIcon.isSystemTrayAvailable()
    loader = Loader(app, has_tray)
    instance.opened.connect(loader.open)
    instance.replaced.connect(app.quit)
    app.aboutToQuit.connect(loader.stop)
    app.aboutToQuit.connect(instance.release)
    loader.start(background)
    return app.exec()


def run_uninstall() -> int:
    app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])  # noqa: F841, the connection below needs one
    install.clean_up_unpacked()  # first: what the running loader unpacked is still in use now, and it takes that away itself
    instance = SingleInstance(version="9999")  # kept until all is removed, so that one that's opened meanwhile doesn't run
    if not instance.claim(background=True, wait_silent=True):  # closes the running loader
        log.warning("The running loader didn't close, so nothing was removed")  # two at once would share its files and logins
        warn("dawqol is still running and didn’t close. Quit it from the tray, then uninstall again.")
        return 1
    install.uninstall()
    return 0


def warn(text: str) -> None:
    """Says so in a box of Windows' own: uninstalling has no window, and Installed apps doesn't show what went wrong."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x30)  # MB_ICONWARNING
