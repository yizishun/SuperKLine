"""Stable, per-user loopback address for the portfolio service."""

import errno
import hashlib
import os
import re
import secrets
import socket
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

LOOPBACK = "127.0.0.1"


def instance_id(path):
    # Identify duplicate launches without sending the private path to an unknown listener.
    return hashlib.sha256(path.encode("ascii")).hexdigest()


def _running(port, path):
    try:
        with closing(HTTPConnection(LOOPBACK, port, timeout=1)) as client:
            client.request("HEAD", "/")
            response = client.getresponse()
            return response.status == 204 and response.getheader("X-Portfolio-Instance") == instance_id(path)
    except (OSError, HTTPException):
        return False


def bind_panel(sock: socket.socket, address: Path):
    """Return host, private path and whether this process owns the listening socket."""
    address.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        saved = address.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        saved = None
    if saved is not None:
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})(/[a-zA-Z0-9_-]{32}/)", saved)
        if not match or not 1024 <= int(match[1]) <= 65535:
            raise SystemExit("持仓地址文件无效，请检查 " + str(address))
        port, path = int(match[1]), match[2]
    else:
        port, path = 0, "/" + secrets.token_urlsafe(24) + "/"
    try:
        sock.bind((LOOPBACK, port))
        sock.listen()
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE or not port:
            raise
        if _running(port, path):
            return f"{LOOPBACK}:{port}", path, False
        raise SystemExit(f"端口 {port} 被占用，无法确认是当前持仓面板。请释放端口后重试。") from None
    host = f"{LOOPBACK}:{sock.getsockname()[1]}"
    if saved is None:
        # Exclusive creation prevents simultaneous launches from overwriting a bookmark.
        try:
            with open(
                address, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)
            ) as file:
                file.write(f"http://{host}{path}\n")
        except FileExistsError:
            raise SystemExit("持仓面板正在启动，请稍后重新打开。") from None
    return host, path, True
