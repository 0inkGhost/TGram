"""Local owner entry point, deliberately separate from MCP and its bearer tokens."""
import json
import os
import sys
from pathlib import Path

from .db import Store
from .folders import FolderRequest, authorize_once
from .read import ToolDenied


def approve_batch(store, batch):
    if not isinstance(batch, dict) or set(batch) != {"client", "account", "folder_id", "title", "chat_ids"}:
        raise ToolDenied("INVALID_ARGUMENTS")
    if not all(isinstance(batch[x], str) and batch[x].strip() for x in ("client", "account")):
        raise ToolDenied("INVALID_ARGUMENTS")
    account = store.account(batch["account"])
    with store.transaction() as db:
        clients = db.execute("SELECT id FROM clients WHERE name=? AND blocked=0", (batch["client"],)).fetchall()
    if not account or len(clients) != 1:
        raise ToolDenied("FOLDER_SCOPE_INVALID")
    req = FolderRequest(batch["folder_id"], batch["title"], batch["chat_ids"])
    authorize_once(store, clients[0][0], account.id, req)


def main():
    if sys.platform == "win32":
        home = Path(os.environ["APPDATA"])
        if not home.is_absolute():
            raise SystemExit("WINDOWS_APPDATA_REQUIRED")
        path = home / "tgmcp" / "state.db"
    else:
        from .platform_support import runtime_platform, state_path
        path = state_path(runtime_platform())
    if not path.is_file():
        raise SystemExit("STATE_NOT_FOUND")
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("BATCH_TOO_LARGE")
        batch = json.loads(raw.decode("utf-8-sig"))
        approve_batch(Store(path), batch)
    except (ValueError, KeyError, TypeError, ToolDenied):
        raise SystemExit("FOLDER_APPROVAL_FAILED") from None
    print("FOLDER_BATCH_APPROVED_300S")


if __name__ == "__main__":
    main()
