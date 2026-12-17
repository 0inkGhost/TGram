"""Native acceptance check using only artificial state; no Telegram login or external sends."""
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from starlette.testclient import TestClient
from telethon import types

from tgmcp.approval_window import DesktopApproval, create_window
from tgmcp.dashboard import Dashboard
from tgmcp.db import Store
from tgmcp.mcp_server import create_app
from tgmcp.platform_support import prepare_private_posix, runtime_platform
from tgmcp.read import ReadGateway
from tgmcp.secrets import platform_vault
from tgmcp.telegram import TelegramReads
from tgmcp.write import WriteGateway


class FakeHistory:
    async def get_input_entity(self, _chat):
        return types.InputPeerUser(456, 42)

    async def iter_messages(self, _target, **kwargs):
        yield SimpleNamespace(id=11, chat_id=456, date=datetime.now(UTC), out=False, raw_text="synthetic")


def check_core(directory):
    store = Store(directory / "state.db")
    store.add_account("fixture", 123, None, b"synthetic")
    token = store.create_client("fixture")
    adapter = TelegramReads(None)
    adapter._client = AsyncMock(return_value=FakeHistory())
    gateway = ReadGateway(store, adapter)
    writer = WriteGateway(gateway, DesktopApproval())
    origin = "http://127.0.0.1:18765"
    with TestClient(create_app(gateway, port=18765, writer=writer), base_url=origin) as web:
        def call(name, arguments):
            response = web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}},
                                headers={"Authorization": "Bearer " + token,
                                         "Accept": "application/json, text/event-stream"})
            assert response.status_code == 200
            return response.json()["result"]

        page = call("get_incoming_updates", {"account": "fixture", "chat": "456", "after_id": 10})
        assert not page["isError"] and page["structuredContent"]["next_after_id"] == 11
        denied = call("send_message", {"account": "fixture", "chat": "456", "text": "synthetic"})
        assert denied["isError"]
    dashboard = Dashboard(store, port=18765)
    with TestClient(dashboard.app, base_url=origin) as web:
        assert web.post("/dashboard/unlock", data={"code": dashboard.auth.issue_grant()},
                        headers={"Origin": origin}, follow_redirects=False).status_code == 303
        assert web.get("/dashboard/settings").status_code == 200


def check_window():
    closed = threading.Event()
    closed.set()
    window, answer = create_window({
        "tool": "send_message", "account_label": "Fixture", "account_id": 123,
        "chat_title": "Fixture", "chat_id": 456, "message_id": None, "value": "Synthetic approval",
    }, closed)
    window.withdraw()
    window.mainloop()
    assert answer == [False]


def main():
    platform = runtime_platform()
    if platform not in {"darwin", "linux"}:
        raise RuntimeError("POSIX_CHECK_ONLY")
    platform_vault(platform)  # Availability only; no secret is read or written.
    with TemporaryDirectory(prefix="tgmcp-posix-check-") as tmp:
        directory = Path(tmp) / "private"
        prepare_private_posix(directory)
        check_core(directory)
        prepare_private_posix(directory)
        check_window()
    print("Native check PASS: keyring availability, private files, local MCP, read-only default, dashboard, Tk cancellation.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - Never emit upstream credentials or details.
        code = str(error)
        print(code if code in {"POSIX_CHECK_ONLY", "LINUX_SECRET_SERVICE_UNAVAILABLE", "MACOS_KEYCHAIN_UNAVAILABLE",
                              "POSIX_STATE_NOT_PRIVATE"} else f"NATIVE_CHECK_FAILED ({type(error).__name__})",
              file=sys.stderr)
        sys.exit(1)
