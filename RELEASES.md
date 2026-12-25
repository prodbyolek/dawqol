# Releases

The loaders everybody gets from dawqol.com, newest first. A download is exactly the file we released when its SHA-256
is the one here.

| Version | Released | Size | SHA-256 | Built with |
| --- | --- | --- | --- | --- |
| 0.9.1 | 2026-12-20 15:45 UTC | 30,319,840 bytes | `7659a8d20c9c16fd756e924670d34c09373baa66c812abd2190ecd1624289dcc` | Python 3.9.13, PyInstaller 6.22.3 |

Your download’s SHA-256, in PowerShell: `Get-FileHash .\dawqol.exe`. Then check that it’s made of the code here with
`tools/verify.py` and the Python and PyInstaller named above (see [README.md](README.md)). Each version’s code has a
tag, like `v0.9.1`.

## Every update is signed

The loader keeps itself up to date. Every update is signed with Ed25519, and the loader checks it on your computer
before it installs anything: the signature over the version and its SHA-256 must fit the public key, `PUBLIC_KEY` in
[dawqol/update.py](dawqol/update.py), and the file it downloads must have exactly that SHA-256. Otherwise it throws the
download away. The key that signs updates isn’t on dawqol.com’s server, so even somebody who took over the server
couldn’t make your installed loader install another program. A first download comes from that server, though: that’s
what the SHA-256 above is for, kept here on GitHub, apart from the server.

The signature of 0.9.1, over the text `dawqol loader 0.9.1 7659a8d20c9c16fd756e924670d34c09373baa66c812abd2190ecd1624289dcc`:

    03da190a979396a2653e02ac11f8bbd9bcbdb09bf4fc37a7f1b91089450855a164293ca1ad99b7e5203da507683caa14e81202348b472f5b70d97aaa44471c07

Check it with the loader’s own code, from this folder (any Python 3.9 or newer, nothing to install):

    python -c "from dawqol.update import is_genuine; print(is_genuine({'version': '0.9.1', 'sha256': '7659a8d20c9c16fd756e924670d34c09373baa66c812abd2190ecd1624289dcc', 'signature': '03da190a979396a2653e02ac11f8bbd9bcbdb09bf4fc37a7f1b91089450855a164293ca1ad99b7e5203da507683caa14e81202348b472f5b70d97aaa44471c07'}))"

It prints `True`.
