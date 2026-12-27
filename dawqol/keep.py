"""Keeps this computer's dawqol login, and its Telegram login for Auto-send. On Windows only this Windows user can
decrypt them."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

from .config import data_dir, put_on_disk

log = logging.getLogger(__name__)


def _path(name: str) -> Path:
    """Those it keeps: telegram-before is a dawqol login that ended, until its Telegram login is ended too (telegram.py).
    Uninstalling removes them all (install.py)."""
    return {"login": data_dir() / "login", "telegram": data_dir() / "telegram", "telegram-before": data_dir() / "telegram-before"}[name]


def _windows_crypt(function: str, data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    source = Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    result = Blob()
    never_ask = 1  # CRYPTPROTECT_UI_FORBIDDEN
    call = getattr(ctypes.WinDLL("crypt32", use_last_error=True), function)
    if not call(ctypes.byref(source), None, None, None, None, never_ask, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(ctypes.cast(result.data, ctypes.c_void_p))


def save_secret(name: str, data: bytes) -> None:
    if sys.platform == "win32":
        data = _windows_crypt("CryptProtectData", data)
    path = _path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as file:
        file.write(data)
    put_on_disk(temporary)
    temporary.replace(path)


def load_secret(name: str) -> Optional[bytes]:
    try:
        data = _path(name).read_bytes()
        if sys.platform == "win32":
            data = _windows_crypt("CryptUnprotectData", data)
        return data or None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:  # copied from another computer, or damaged
        log.warning("The saved %s can't be used (%s)", name, error)
        return None


def forget_secret(name: str) -> None:
    try:
        _path(name).unlink(missing_ok=True)
    except OSError as error:
        log.warning("Could not delete the saved %s (%s)", name, error)


def save_login(token: str) -> None:
    save_secret("login", token.encode())


def load_login() -> Optional[str]:
    data = load_secret("login")
    try:
        return data.decode() if data else None
    except ValueError:
        return None


def forget_login() -> None:
    forget_secret("login")
