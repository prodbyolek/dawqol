"""The loader's login window, without showing it."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

from dawqol import app  # noqa: E402
from dawqol.link import LinkState  # noqa: E402


class StartTests(unittest.TestCase):
    """Starting with the computer: a login sets what the tick shows."""

    def setUp(self):
        self.qt = QApplication.instance() or QApplication([])
        self.on = False
        pretend = mock.Mock()  # the real ones would change this computer
        pretend.autostart.available.return_value = True
        pretend.autostart.is_enabled.side_effect = lambda: self.on
        pretend.autostart.set_enabled.side_effect = lambda on: setattr(self, "on", on)
        pretend.load_login.return_value = None
        for name in ("autostart", "save_login", "forget_login", "load_login", "config_path"):
            patcher = mock.patch.object(app, name, getattr(pretend, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.loader = mock.MagicMock(window=app.LoginWindow())  # only the window is real
        self.tick = self.loader.window.startup

    def log_in(self):
        self.loader._login = login = object()
        app.Loader._finish_login(self.loader, (login, "token"), "")

    def test_the_tick_counts_at_every_login(self):
        self.log_in()
        self.assertTrue(self.on)  # it's ticked the first time
        for wanted in (False, True):
            app.Loader.log_out(self.loader)
            self.tick.click()
            self.log_in()
            self.assertIs(self.on, wanted)

    def test_the_tick_shows_what_is_set(self):
        for leave in (app.Loader.log_out, lambda loader: app.Loader._show_link(loader, (loader._link, LinkState("logged out")))):
            self.tick.setChecked(True)
            self.log_in()
            self.on = False  # switched off on dawqol.com
            self.loader._link = mock.Mock()
            leave(self.loader)
            self.assertFalse(self.tick.isChecked())
            self.log_in()
            self.assertFalse(self.on)

    def test_only_a_first_start_ticks_it_by_itself(self):
        with tempfile.TemporaryDirectory() as folder:
            app.config_path.return_value = settings = Path(folder, "config.json")

            def ticked():
                self.loader.window = app.LoginWindow()
                app.Loader.start(self.loader, background=True)
                return self.loader.window.startup.isChecked()  # nothing is set in here

            self.assertTrue(ticked())
            settings.write_text("{}")
            self.assertFalse(ticked())  # logged out here before
            with mock.patch("os.stat", side_effect=PermissionError):
                self.assertTrue(ticked())  # Windows doesn't let it look: it starts anyway
            settings.with_name("login").write_text("x")
            self.assertTrue(ticked())  # the folder came along from another computer, where nobody can read the login


if __name__ == "__main__":
    unittest.main()
