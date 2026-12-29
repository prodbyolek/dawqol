# Releases

The loaders everybody gets from dawqol.com, newest first. A download is exactly the file we released when its SHA-256
is the one here.

| Version | Released | Size | SHA-256 | Built with |
| --- | --- | --- | --- | --- |
| 0.15.0 | 2026-12-29 11:12 UTC | 31,267,476 bytes | `6465cf2fde0dbf9778450b886fd3136074a5dc5b527045d7595f8b2a339494d9` | Python 3.9.13, PyInstaller 6.22.3 |
| 0.9.2 | 2026-12-27 15:11 UTC | 30,336,982 bytes | `7a34494bdf758497b90de94425cba0e0ba4758424a532603a149e2581fc36fb6` | Python 3.9.13, PyInstaller 6.22.3 |
| 0.9.1 | 2026-12-20 15:45 UTC | 30,319,840 bytes | `7659a8d20c9c16fd756e924670d34c09373baa66c812abd2190ecd1624289dcc` | Python 3.9.13, PyInstaller 6.22.3 |

Your download’s SHA-256, in PowerShell: `Get-FileHash .\dawqol.exe`. Then check that it’s made of the code here with
`tools/verify.py` and the Python and PyInstaller named above (see [README.md](README.md)). Each version’s code has a
tag, like `v0.15.0`.

## Compiled from C

Two parts of the loader are compiled from C here: Audio Monitor’s library and its plugin. verify.py checks them by these
SHA-256s. Built from `native/` with Zig 0.17.1, by `tools/native/make.py` and `tools/native/plugin.py`, they come out
byte for byte the same.

| Version | Inside dawqol.exe | SHA-256 | Built by |
| --- | --- | --- | --- |
| 0.15.0 | `dawqol/dqm.dll` | `b107f8b64d8de2620cc94d934180905674b2078b8fa42adfc8a534fb432c9d56` | `tools/native/make.py` |
| 0.15.0 | `dawqol/plugin/dawqol Monitor.vst3` | `3b31f6fa54d6f00100b41d3bbab9b9c1d7f44af6536b16643a2685d1455cfaea` | `tools/native/plugin.py` |

## Every update is signed

The loader keeps itself up to date. Every update is signed with Ed25519, and the loader checks it on your computer
before it installs anything: the signature over the version and its SHA-256 must fit the public key, `PUBLIC_KEY` in
[dawqol/update.py](dawqol/update.py), and the file it downloads must have exactly that SHA-256. Otherwise it throws the
download away. The key that signs updates isn’t on dawqol.com’s server, so even somebody who took over the server
couldn’t make your installed loader install another program. A first download comes from that server, though: that’s
what the SHA-256 above is for, kept here on GitHub, apart from the server.

The signature of 0.15.0, over the text `dawqol loader 0.15.0 6465cf2fde0dbf9778450b886fd3136074a5dc5b527045d7595f8b2a339494d9`:

    552e2d7ae3e031e73c62d315d2397e37435e10cc9931c47e471533e6a1785e54552b3333b456cec02abb666f2e9252d412023cc1a5152690109a28f58c8edd01

Check it with the loader’s own code, from this folder (any Python 3.9 or newer, nothing to install):

    python -c "from dawqol.update import is_genuine; print(is_genuine({'version': '0.15.0', 'sha256': '6465cf2fde0dbf9778450b886fd3136074a5dc5b527045d7595f8b2a339494d9', 'signature': '552e2d7ae3e031e73c62d315d2397e37435e10cc9931c47e471533e6a1785e54552b3333b456cec02abb666f2e9252d412023cc1a5152690109a28f58c8edd01'}))"

It prints `True`.
