# dawqol loader

The loader is the small program behind [dawqol.com](https://dawqol.com)’s Discord status, Shortcuts, DAW themes and
Auto-send on Telegram, for FL Studio and Ableton Live on Windows. Everything is set on dawqol.com: the program itself only
has a login window and an icon in the tray.

This is the version everybody gets, **0.9.1**. Newer versions arrive here on the day everybody gets them. The website
and its server aren’t part of this repository.

## Check a download

1. Its SHA-256 must be the one in [RELEASES.md](RELEASES.md). In PowerShell, in the folder it’s in:
   `Get-FileHash .\dawqol.exe`. The installed loader is an exact copy of it, until it updates itself:
   `Get-FileHash $env:LOCALAPPDATA\Programs\dawqol\dawqol.exe`
2. Check that it’s made of the code here. From this folder, with the Python and the PyInstaller that RELEASES.md names
   for its version (for 0.9.1: Python 3.9 and `pip install pyinstaller==6.22.3`):

       python -I tools/verify.py <path to dawqol.exe>

   It compares every module of dawqol’s code and every file dawqol carries with this folder, and all the Python code
   that runs when the program starts, before dawqol’s: `tools/launcher.py` and PyInstaller’s own start-up code. It ends
   with one line: the same, or not. It only reads the program, it never starts it.

verify.py also says which version the program is. When it’s another one than this folder’s, check out that version’s
code first: each release has a tag, like `git checkout v0.9.1`.

A program you build yourself is never byte-identical to ours, because build times and folders end up in it. Its code is
the same, and that’s what verify.py compares. It doesn’t check the rest of what the program carries: PyInstaller’s
bootloader, Python itself and the libraries in [pyproject.toml](pyproject.toml).

## Build it

On Windows, with Python 3.9:

    python -m venv .venv
    .venv\Scripts\python -m pip install -e ".[build]"
    .venv\Scripts\python -m PyInstaller --noconfirm tools/dawqol.spec

The program is then `dist\dawqol.exe`.

## What it connects to

- **dawqol.com**, over HTTPS and one WebSocket: to log in, for your settings and what the site shows about this
  computer, for updates, for the pictures in your FL Studio themes, and for the messages and files Auto-send sends.
- **The Discord app on the same computer**, through Discord’s local connection, to show your status. Discord itself
  fetches the logos in it from dawqol.com.
- **Telegram**, only once you link it for Auto-send: the messages then go out from your own Telegram account.

On this computer only, it also listens on 127.0.0.1 while you log in, for the browser to come back with a one-time code,
and keeps a local pipe so that only one copy runs.

## Licence

GPL-3.0-only: see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md). The licence gives no rights to the name “dawqol” or
its logo, so if you share a changed version, please give it a name and a logo of its own.

## Security

Found a problem? Please tell us privately: see [SECURITY.md](SECURITY.md).

## Tests

Here are `tests/test_login.py` (the login window) and `tests/test_telegram.py` (Auto-send’s Telegram, against a
pretend Telegram and a pretend dawqol.com). After the install above:
`.venv\Scripts\python -m unittest tests.test_login tests.test_telegram`. On a computer where the loader runs, first point
DAWQOL_HOME and DAWQOL_INSTALL at empty folders: the tests then use those. The loader’s other tests need the website’s
code, which isn’t part of this repository, or change Windows’ registry.
