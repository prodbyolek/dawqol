"""The loader's login window, without showing it."""
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

from dawqol import app, config  # noqa: E402
from dawqol.backends import Window  # noqa: E402
from dawqol.discord import DiscordPresence  # noqa: E402
from dawqol.engine import Engine  # noqa: E402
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
        for name in ("autostart", "save_login", "forget_login", "load_login", "config_path", "forget_config"):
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


class FirstSettingsTests(unittest.TestCase):
    """Nothing goes to Discord until it's known what this person shows. Everything real but the link, Discord and the DAW."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Path(folder.name, "config.json")
        self.shown = shown = []  # what Discord got
        self.login, test = None, self

        class Discord:
            def connect(self):
                pass

            def update(self, **fields):
                shown.append(fields["state"])

            def clear(self):
                shown.append("nothing")

            def close(self):
                pass

        for where, name, value in ((config, "data_dir", lambda: self.settings.parent), (app, "autostart", mock.Mock()), (app, "Link", mock.Mock()), (app, "Updater", mock.Mock()),
                                   (app, "save_login", lambda token: setattr(test, "login", token)), (app, "forget_login", lambda: setattr(test, "login", None)),
                                   (app, "load_login", lambda: test.login)):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        app.autostart.is_enabled.return_value, self.discord = False, Discord
        self.now = time.monotonic()
        self.start()

    def start(self):
        """The loader starts, and one that ran has quit."""
        window = Window(1, "Secret song - Ableton Live 12 Suite", r"C:\ProgramData\Ableton\Live 12 Suite\Program\Ableton Live 12 Suite.exe", "Ableton Live Window Class", True, 999)
        self.loader = loader = mock.MagicMock(engine=Engine(None, DiscordPresence(self.discord), lambda: [window]), _link=None, _leaving=[])
        loader.engine.start = mock.Mock()  # look() does what its thread would
        for name in ("_connect", "_configure", "_apply", "_refresh_tray"):
            setattr(loader, name, lambda *given, does=getattr(app.Loader, name), **how: does(loader, *given, **how))
        app.Loader.start(loader, background=True)

    def look(self):
        self.now += 60  # so that Discord takes the next one
        self.loader.engine.tick(self.now)
        said, self.shown[:] = list(self.shown), []
        return said

    def log_in(self):
        self.loader._login = login = object()
        app.Loader._finish_login(self.loader, (login, "token"), "")

    def dawqol_com_says(self, settings):
        app.Link.call_args.kwargs["on_config"](settings)

    def test_on_a_new_computer(self):
        self.log_in()
        self.assertEqual(self.look(), [])
        self.dawqol_com_says(replace(config.Config(), show_project_name=False))
        self.assertEqual(self.look(), [None])
        self.dawqol_com_says(config.Config())
        self.assertEqual(self.look(), ["Project: Secret song"])

    def test_somebody_else_logs_in_on_the_same_computer(self):
        self.log_in()
        self.dawqol_com_says(replace(config.Config(), custom_plugins={"VINE": "synth"}))
        self.assertEqual(self.look(), ["Project: Secret song"])
        app.Loader.log_out(self.loader)
        self.assertEqual(self.look(), ["nothing"])
        self.log_in()
        self.assertEqual(self.look(), [])
        self.assertEqual(app.Link.call_args.args[1], config.Config())  # nor anything else of the one before
        self.start()  # still nothing has come from dawqol.com
        self.assertEqual(self.look(), [])
        self.dawqol_com_says(replace(config.Config(), share_on_discord=False))
        self.assertEqual(self.look(), ["nothing"])
        self.start()
        self.assertEqual(self.look(), ["nothing"])

    def test_somebody_else_logs_in_and_the_settings_from_before_cant_be_changed(self):
        self.log_in()
        self.dawqol_com_says(config.Config())
        app.Loader.log_out(self.loader)
        self.look()
        with mock.patch.object(app, "forget_config", side_effect=PermissionError), self.assertLogs("dawqol.app", "ERROR"):
            self.log_in()
        self.assertEqual((self.login, self.look()), ("token", []))

    def test_their_own_settings_count_at_once(self):
        self.log_in()
        self.dawqol_com_says(config.Config())
        self.start()
        self.assertEqual(self.look(), ["Project: Secret song"])  # also without internet
        self.assertEqual(self.words("offline"), "Offline, using your last settings")

    def test_settings_that_are_gone_or_damaged(self):
        self.log_in()
        self.dawqol_com_says(config.Config())
        for damage in (self.settings.unlink, lambda: self.settings.write_bytes(bytes(300)), lambda: self.settings.write_text("[]")):
            damage()
            self.start()
            self.assertEqual(self.look(), [])
            self.assertEqual(self.words("offline"), "Offline, waiting for your settings")
            self.loader.downloads.clear.assert_not_called()  # only Discord waits
            self.loader.keys.configure.assert_called_once_with(config.Config())

    def test_somebody_who_isnt_in_the_beta(self):
        self.log_in()
        self.dawqol_com_says(None)
        self.assertEqual((self.look(), self.words("waitlist")), ([], "Waiting for beta access"))
        self.start()
        self.assertEqual(self.look(), [])
        app.Loader.log_out(self.loader)
        self.loader.window.reset_mock()
        self.start()
        self.loader.window.show_startup.assert_called_once_with()  # it still knows that somebody logged out here

    def words(self, kind):
        self.loader._link_state = LinkState(kind)
        app.Loader._refresh_tray(self.loader)
        return self.loader._status.setText.call_args.args[0]


class LookTests(unittest.TestCase):
    def test_every_headline_has_its_picture(self):
        """They're drawn from login.png: a new text needs a new picture (tools/make_login.py)."""
        QApplication.instance() or QApplication([])
        window = app.LoginWindow()
        scene = window._scene.toImage()
        self.assertEqual(scene.width(), 2 * app.WIDTH)
        for show in (window.show_login, window.show_waiting):
            show()
            top = 2 * app.Headline.PLACES[window.title.text()]
            self.assertGreaterEqual(scene.height(), top + 96)
            self.assertTrue(any(scene.pixelColor(x, top + 46).alpha() for x in range(0, 400, 2)), window.title.text())


class PartsTests(unittest.TestCase):
    PRETENDED = ("Engine", "DiscordPresence", "Downloads", "Telegram", "Folders", "Cleaner", "Skins", "FlSkins", "MonitorHost", "Plugin", "get_live", "get_fl", "get_shortcut_keys", "get_window_lister")

    def test_the_cleaner_knows_what_came_in_on_the_file_managers_page(self):
        """What came from the internet opens only by hand there too, also on a stick that keeps no such marks."""
        qt = QApplication.instance() or QApplication([])
        with mock.patch.multiple(app, **{name: mock.DEFAULT for name in self.PRETENDED}) as made:
            loader = app.Loader(qt, has_tray=False)
        self.assertEqual(made["Cleaner"].call_args.kwargs["came_in"], loader.folders.came_in)


class UpdateTests(unittest.TestCase):
    def test_an_update_waits_for_the_cleaner_the_file_manager_and_the_meters(self):
        """The new version closes this one, whatever it's doing."""
        loader = mock.MagicMock()
        with mock.patch.object(app, "Link"), mock.patch.object(app, "load_config"), mock.patch.object(app, "Updater") as updater:
            app.Loader._connect(loader, "token")
        for cleaning, moving, listening in ((False, False, False), (True, False, False), (False, True, False), (False, False, True)):
            loader.cleaner.busy, loader.folders.busy, loader.monitor.busy = cleaning, moving, listening
            self.assertIs(updater.call_args[0][1](), cleaning or moving or listening)


if __name__ == "__main__":
    unittest.main()
