"""Owner commands and single-instance startup. No extra HTTP control endpoints."""

import asyncio
import errno
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .db import Store
from .platform_support import runtime_platform, state_path

BUILD = "2026.12.16-8"


@contextmanager
def lock(store, name):
    # A separate, empty SQLite file gives us a cross-platform process lock.
    # No long-lived transaction on the state database. OS releases on crash.
    with closing(
        sqlite3.connect(store.path.with_name(name + ".lock"), timeout=0)
    ) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            yield False
        else:
            yield True


def _instance(db):
    row = db.execute(
        "SELECT value FROM settings WHERE key='daemon_instance'"
    ).fetchone()
    return json.loads(row[0]) if row else None


def status(store):
    with store.transaction() as db:
        instance = _instance(db)
        accounts = [
            dict(row)
            for row in db.execute(
                "SELECT slot,status,read_only FROM accounts ORDER BY slot"
            )
        ]
    if instance:
        with lock(store, "daemon") as free:
            if not free:
                return dict(
                    running=True,
                    accounts=accounts,
                    **{k: instance[k] for k in ("pid", "port", "build")},
                )
    return {"running": False, "accounts": accounts}


def logs(store, limit):
    if not 1 <= limit <= 500:
        raise ValueError("LOG_LIMIT_INVALID")
    with store.transaction() as db:
        rows = db.execute(
            """SELECT l.id,l.ts,a.slot,l.action,l.tool,l.decision,l.ok FROM audit_log l
          LEFT JOIN accounts a ON l.account_id=a.id ORDER BY l.id DESC LIMIT ?""",
            (limit,),
        )
        return [dict(row) for row in rows]


def stop(store):
    if not status(store)["running"]:
        return False
    with store.transaction(immediate=True) as db:
        instance = _instance(db)
        if not instance:
            return False
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES ('daemon_stop',?)",
            (instance["nonce"],),
        )
    for _ in range(60):
        time.sleep(0.25)
        with lock(store, "daemon") as free:
            if free:
                return True
        with store.transaction() as db:
            current = _instance(db)
            if current and current != instance:
                return True
    raise RuntimeError("STOP_TIMEOUT")


async def monitor(store, server):
    while not server.started:
        await asyncio.sleep(0.1)
    nonce = secrets.token_hex(16)
    info = {"pid": os.getpid(), "port": server.config.port, "build": BUILD, "nonce": nonce}
    with store.transaction(immediate=True) as db:
        db.execute("DELETE FROM settings WHERE key='daemon_stop'")
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('daemon_instance',?)",
            (json.dumps(info),),
        )
    try:
        while not server.should_exit:
            await asyncio.sleep(0.75)
            with store.transaction() as db:
                if db.execute(
                    "SELECT 1 FROM settings WHERE key='daemon_stop' AND value=?",
                    (nonce,),
                ).fetchone():
                    server.should_exit = True
    finally:
        with store.transaction(immediate=True) as db:
            db.execute(
                "DELETE FROM settings WHERE key IN ('daemon_instance','daemon_stop')"
            )


def can_start(store, port, token):
    if port != store.dashboard_port() or not re.fullmatch(
        r"[a-zA-Z0-9_-]{43}", token or ""
    ):
        return False
    cid = store.authenticate(token)
    return bool(
        cid
        and store.public_scope(cid) is None
        and store.bound_history_scope(cid) is None
    )


def _listening(port):
    with socket.socket() as sock:
        # Windows can take just over two seconds to report loopback refusal.
        sock.settimeout(5)
        result = sock.connect_ex(("127.0.0.1", port))
        if result not in (0, errno.ECONNREFUSED, 10061):
            raise RuntimeError("MCP_CONNECTION_FAILED")
        return result == 0


def ensure_started(port, token):
    if not 1024 <= port <= 65535:
        raise ValueError("PORT_INVALID")
    if _listening(port):
        return
    platform = runtime_platform()
    if platform != "win32" or os.environ.get("TGMCP_SERVER_KEY_FILE"):
        raise RuntimeError("DAEMON_START_UNAVAILABLE")
    store = Store(state_path(platform), existing_only=True)
    if not can_start(store, port, token):
        raise RuntimeError("DAEMON_START_DENIED")
    with lock(store, "autostart") as starter:
        child = None
        if starter and not _listening(port):
            with lock(store, "daemon") as free:
                if free:
                    exe = Path(sys.executable).with_name("pythonw.exe")
                    if not exe.is_file():
                        exe = Path(sys.executable)
                    env = {
                        k: v
                        for k, v in os.environ.items()
                        if k.upper()
                        in {
                            "APPDATA",
                            "LOCALAPPDATA",
                            "USERPROFILE",
                            "TEMP",
                            "TMP",
                            "SYSTEMROOT",
                            "WINDIR",
                            "PROGRAMFILES",
                            "PROGRAMFILES(X86)",
                            "PROGRAMDATA",
                            "TCL_LIBRARY",
                            "TK_LIBRARY",
                            "HOMEDRIVE",
                            "HOMEPATH",
                            "USERNAME",
                            "USERDOMAIN",
                            "PATH",
                            "COMSPEC",
                            "PATHEXT",
                        }
                    }
                    child = subprocess.Popen(
                        [str(exe), "-I", "-B", "-m", "tgmcp", "serve", "--tray"],
                        cwd=exe.parent,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=env,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if _listening(port):
                return
            if child and child.poll() is not None:
                break
        raise RuntimeError("DAEMON_START_FAILED")
