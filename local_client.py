"""Small standard-library client for one local Mnemonikon profile."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import stat


MAX_BYTES = 1024 * 1024
VERSION = 1


class ServiceError(RuntimeError):
    """The service rejected the operation. Transport failures raise OSError."""


def private_directory(path: Path, *, create=False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Expected a private, user-owned directory")


def socket_path(home: Path, profile: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", profile):
        raise ValueError("Invalid profile name")
    path = home / "run" / f"{profile}.sock"
    if len(os.fsencode(path)) > 103:
        raise ValueError("Socket path too long. Choose a shorter home or profile")
    return path


def encode(value) -> bytes:
    data = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if len(data) > MAX_BYTES:
        raise ValueError("Message too large")
    return data


class LocalClient:
    """One bounded JSON request per socket. No implicit retries or local fallback."""

    def __init__(self, home="~/.mnemonikon", profile="default", *, timeout=15):
        self.home = Path(home).expanduser().absolute()
        self.path = socket_path(self.home, profile)
        self.timeout = timeout

    def request(self, method: str, **params):
        payload = encode({"version": VERSION, "method": method, "params": params})
        private_directory(self.home)
        private_directory(self.path.parent)
        info = self.path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Expected a private, user-owned socket")
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(self.timeout)
            connection.connect(str(self.path))
            connection.sendall(payload)
            with connection.makefile("rb") as stream:
                data = stream.readline(MAX_BYTES + 1)
        if not data.endswith(b"\n") or len(data) > MAX_BYTES:
            raise ServiceError("incomplete_response")
        response = json.loads(data)
        if response.get("version") != VERSION:
            raise ServiceError("version_mismatch")
        if "error" in response:
            raise ServiceError(response["error"])
        return response["result"]
