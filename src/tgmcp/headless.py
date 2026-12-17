"""Linux-only encrypted credential backend and local owner console. Never bind a TCP admin port."""

import asyncio
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import struct
import sys
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet

from .platform_support import validate_private_stat


class ServerVault:
    def __init__(self, path, key):
        self.path = path
        self.box = Fernet(key)
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS vault(id TEXT PRIMARY KEY, encrypted BLOB NOT NULL)"
            )

    @staticmethod
    def name(service, username):
        return hashlib.sha256(json.dumps([service, username]).encode()).hexdigest()

    def get_password(self, service, username):
        key = self.name(service, username)
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT encrypted FROM vault WHERE id=?", (key,)
            ).fetchone()
        if row is None:
            return None
        name, value = json.loads(self.box.decrypt(row[0]))
        if name != key:
            raise RuntimeError("CREDENTIAL_BINDING_MISMATCH")
        return value

    def set_password(self, service, username, password):
        key = self.name(service, username)
        encrypted = self.box.encrypt(json.dumps([key, password]).encode())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO vault VALUES (?,?)", (key, encrypted))


def vault(directory, key_path):
    if (
        sys.platform != "linux"
        or not key_path.is_absolute()
        or key_path.resolve().is_relative_to(directory.resolve())
    ):
        raise RuntimeError("SEPARATE_LINUX_SERVER_KEY_REQUIRED")
    validate_private_stat(key_path.lstat(), os.getuid(), directory=False)
    path = directory / "vault.sqlite"
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists() or candidate.is_symlink():
            validate_private_stat(candidate.lstat(), os.getuid(), directory=False)
    return ServerVault(path, key_path.read_bytes().strip())


class ServerApproval:
    def __init__(self):
        self.requests = {}

    async def __call__(self, intent, respond, pending):
        token = secrets.token_hex(16)
        done = asyncio.Event()
        self.requests[token] = (intent, respond, pending, done)
        try:
            while pending() and not done.is_set():
                try:
                    await asyncio.wait_for(done.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            self.requests.pop(token, None)

    def list_pending(self):
        return [
            {"request": token, **vars(intent)}
            for token, (intent, _, pending, done) in self.requests.items()
            if not done.is_set() and pending()
        ]

    def decide(self, key, approve):
        item = self.requests.get(key)
        if not item:
            return False
        _, respond, pending, done = item
        if done.is_set() or not pending():
            return False
        accepted = respond(approve)
        done.set()
        return accepted


def address(path):
    # Abstract sockets vanish with the process. Both ends check the OS identity.
    return (
        "\0tgmcp-"
        + hashlib.sha256(f"{os.getuid()}:{path.resolve()}".encode()).hexdigest()
    )


def same_user(writer):
    sock = writer.get_extra_info("socket")
    if (
        struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[
            1
        ]
        != os.getuid()
    ):
        raise PermissionError("WRONG_OWNER")


async def console_server(path, approval, dashboard):
    async def handle(reader, writer):
        try:
            same_user(writer)
            command = (
                (await asyncio.wait_for(reader.readline(), 5)).decode("ascii").strip()
            )
            if command == "link":
                result = dashboard.owner_url()
            elif command == "list":
                result = approval.list_pending()
            else:
                op, _, token = command.partition(" ")
                result = op in {"approve", "deny"} and approval.decide(
                    token, op == "approve"
                )
            writer.write(json.dumps(result, ensure_ascii=True).encode() + b"\n")
            await writer.drain()
        except (ValueError, OSError, TimeoutError):
            pass
        finally:
            writer.close()

    return await asyncio.start_unix_server(handle, address(path), limit=128)


async def console(path, command):
    reader, writer = await asyncio.open_unix_connection(address(path), limit=2**21)
    try:
        same_user(writer)
        writer.write(command.encode("ascii") + b"\n")
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 5))
    finally:
        writer.close()
