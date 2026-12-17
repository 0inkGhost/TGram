import re

from httpx import AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .folders import ADD
from .mcp_server import READ_TOOLS
from .write import WRITE_TOOLS


async def check_saved_messages(port: int, token: str, label: str) -> int:
    if not 1024 <= port <= 65535:
        raise ValueError("PORT_INVALID")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("CLIENT_TOKEN_INVALID")
    if not 1 <= len(label) <= 64 or label.strip() != label or label.startswith(("@", "+")):
        raise ValueError("ACCOUNT_LABEL_INVALID")

    url = f"http://127.0.0.1:{port}/mcp"
    async with AsyncClient(trust_env=False, timeout=35.0, follow_redirects=False) as http:
        anonymous = await http.post(
            url,
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        if anonymous.status_code != 401:
            raise RuntimeError("ANONYMOUS_ACCESS_CHECK_FAILED")
        http.headers["Authorization"] = f"Bearer {token}"
        async with (
            streamable_http_client(url, http_client=http) as (read, write, _),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            if tools not in (READ_TOOLS, READ_TOOLS | WRITE_TOOLS | {ADD}):
                raise RuntimeError("READ_TOOL_INVENTORY_MISMATCH")
            accounts = _rows(await client.call_tool("list_accounts"), "accounts")
            if sum(row.get("label") == label for row in accounts) != 1:
                raise RuntimeError("TEST_ACCOUNT_NOT_FOUND")
            result = await client.call_tool(
                "get_history", {"account": label, "chat": "me", "limit": 1},
            )
            messages = _rows(result, "messages")
            if len(messages) > 1:
                raise RuntimeError("SAVED_MESSAGES_LIMIT_EXCEEDED")
            return len(messages)


def _rows(result, key):
    content = result.structuredContent
    if result.isError or not isinstance(content, dict) or not isinstance(content.get(key), list):
        raise RuntimeError("MCP_READ_CHECK_FAILED")
    rows = content[key]
    if any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("MCP_READ_CHECK_FAILED")
    return rows
