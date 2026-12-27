# Releases

The loaders everybody gets from dawqol.com, newest first. A download is exactly the file we released when its SHA-256
is the one here.

| Version | Released | Size | SHA-256 | Built with |
| --- | --- | --- | --- | --- |
| 0.9.2 | 2026-12-27 15:11 UTC | 30,336,982 bytes | `7a34494bdf758497b90de94425cba0e0ba4758424a532603a149e2581fc36fb6` | Python 3.9.13, PyInstaller 6.22.3 |
| 0.9.1 | 2026-12-20 15:45 UTC | 30,319,840 bytes | `7659a8d20c9c16fd756e924670d34c09373baa66c812abd2190ecd1624289dcc` | Python 3.9.13, PyInstaller 6.22.3 |

Your download’s SHA-256, in PowerShell: `Get-FileHash .\dawqol.exe`. Then check that it’s made of the code here with
`tools/verify.py` and the Python and PyInstaller named above (see [README.md](README.md)). Each version’s code has a
tag, like `v0.9.2`.

## Every update is signed

The loader keeps itself up to date. Every update is signed with Ed25519, and the loader checks it on your computer
before it installs anything: the signature over the version and its SHA-256 must fit the public key, `PUBLIC_KEY` in
[dawqol/update.py](dawqol/update.py), and the file it downloads must have exactly that SHA-256. Otherwise it throws the
download away. The key that signs updates isn’t on dawqol.com’s server, so even somebody who took over the server
couldn’t make your installed loader install another program. A first download comes from that server, though: that’s
what the SHA-256 above is for, kept here on GitHub, apart from the server.

The signature of 0.9.2, over the text `dawqol loader 0.9.2 7a34494bdf758497b90de94425cba0e0ba4758424a532603a149e2581fc36fb6`:

    5b548a45dcd997a750168113737eb2950bfd2b942c50d4ab94aebf6733db0591f7d2870f4b6e03fcae5ef6e0b07644bd1c994b2342e816e0d42f284617c97800

Check it with the loader’s own code, from this folder (any Python 3.9 or newer, nothing to install):

    python -c "from dawqol.update import is_genuine; print(is_genuine({'version': '0.9.2', 'sha256': '7a34494bdf758497b90de94425cba0e0ba4758424a532603a149e2581fc36fb6', 'signature': '5b548a45dcd997a750168113737eb2950bfd2b942c50d4ab94aebf6733db0591f7d2870f4b6e03fcae5ef6e0b07644bd1c994b2342e816e0d42f284617c97800'}))"

It prints `True`.
