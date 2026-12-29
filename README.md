# dawqol loader

The loader is the small program behind [dawqol.com](https://dawqol.com)’s Discord status, Shortcuts, DAW themes, Send on
Telegram, Your DAWs, the File manager, the Cleaner and the Downloader, for FL Studio and Ableton Live on Windows.
Everything is set on dawqol.com: the program itself only has a login window, a window for picking folders and an icon in
the tray. Its code also has Audio Monitor, meters with a plugin of their own, which isn’t out for everybody yet.

This is the version everybody gets, **0.15.0**. Newer versions arrive here on the day everybody gets them. The website
and its server aren’t part of this repository.

## Check a download

1. Its SHA-256 must be the one in [RELEASES.md](RELEASES.md). In PowerShell, in the folder it’s in:
   `Get-FileHash .\dawqol.exe`. The installed loader is an exact copy of it, until it updates itself:
   `Get-FileHash $env:LOCALAPPDATA\Programs\dawqol\dawqol.exe`
2. Check that it’s made of the code here. From this folder, with the Python and the PyInstaller that RELEASES.md names
   for its version (for 0.15.0: Python 3.9 and `pip install pyinstaller==6.22.3`):

       python -I tools/verify.py <path to dawqol.exe>

   It compares every module of dawqol’s code with this folder, every file dawqol carries byte for byte but one (see
   below), and all the Python code that runs when the program starts, before dawqol’s: `tools/launcher.py` and
   PyInstaller’s own start-up code. It ends with one line: the same, or not. It only reads the program, it never
   starts it.

Two parts of Audio Monitor are compiled from C, its library `dqm.dll` and its plugin, and verify.py checks them by the
SHA-256s in RELEASES.md. Only the library’s sources are here, so that’s the one file it doesn’t compare byte for byte.
The plugin is here as it was built, in `native/plugin/kept`, so it’s also compared byte for byte, and with
`dawqol/monitor_bundle.py`, which notes a fingerprint of its sources too. Built from `native/` with Zig 0.17.1 (see
below), both come out byte for byte with those SHA-256s.

verify.py also says which version the program is. When it’s another one than this folder’s, check out that version’s
code first: each release has a tag, like `git checkout v0.15.0`.

A program you build yourself is never byte-identical to ours, because build times and folders end up in it. Its code is
the same, and that’s what verify.py compares. It doesn’t check the rest of what the program carries: PyInstaller’s
bootloader, Python itself and the libraries in [pyproject.toml](pyproject.toml).

## Build it

On Windows, with Python 3.9:

    python -m venv .venv
    .venv\Scripts\python -m pip install -e ".[build]" ziglang==0.17.1
    .venv\Scripts\python tools/pack.py

The program is then `dist\dawqol.exe`: pack.py checks the plugin in `native/plugin/kept` against
`dawqol/monitor_bundle.py`, builds the library with `tools/native/make.py` and runs PyInstaller. make.py and
`tools/native/plugin.py build`, which builds the plugin, take Zig from `tools/mac/build.py`, which isn’t part of this
repository. These two lines there do the same for them:

    import pathlib, ziglang
    def unpacked(name): return pathlib.Path(ziglang.__file__).parent

## What it connects to

- **dawqol.com**, over HTTPS and one WebSocket: to log in, for your settings and what the site shows about this
  computer, for updates, for the pictures in your FL Studio themes, for the messages and files Send sends, and for the
  files you hand to a tool on the site, like a song you split into stems.
- **The Discord app on the same computer**, through Discord’s local connection, to show your status. Discord itself
  fetches the logos in it from dawqol.com.
- **Telegram**, only once you link it for Send: the messages then go out from your own Telegram account.
- **YouTube and SoundCloud**, for the songs you get with the Downloader, and **Spotify**, only to ask which song a
  Spotify link is. Its three helper programs come from GitHub and PyPI when it needs them, and it only keeps one whose
  SHA-256 is the one in `dawqol/helpers.json`.

On this computer only, it also listens on 127.0.0.1 while you log in, for the browser to come back with a one-time code,
and keeps a local pipe so that only one copy runs. Audio Monitor’s meters are a second copy of the loader that it talks
to through another local pipe. They hear your DAW through Windows, or through the plugin, which leaves them a copy of the
sound in shared memory.

## Licence

GPL-3.0-only: see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md), which also lists what comes from others. The licence
gives no rights to the name “dawqol” or its logo, so if you share a changed version, please give it a name and a logo of
its own.

## Security

Found a problem? Please tell us privately: see [SECURITY.md](SECURITY.md).

## Tests

Here are `tests/test_login.py` (the login window) and `tests/test_telegram.py` (Send’s Telegram, against a pretend
Telegram and a pretend dawqol.com). After the install above: `.venv\Scripts\python -m unittest discover -s tests`. On a
computer where the loader runs, first point DAWQOL_HOME and DAWQOL_INSTALL at empty folders: the tests then use those.
The loader’s other tests need the website’s code, which isn’t part of this repository, or change Windows’ registry.
