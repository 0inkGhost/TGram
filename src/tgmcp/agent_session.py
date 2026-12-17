import asyncio
import json
import re
from base64 import b64encode
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .agent_process import agent_environment, launch_owned
from .agent_rpc import CodexWire

PROFILE = "tgmcp-agent"
_POLICY = {"approvalPolicy": "never", "approvalsReviewer": "user"}


@dataclass(frozen=True)
class ImageDraft:
    text: str
    image: bytes


@asynccontextmanager
async def open_agent(executable, workspace, home, protected_paths, *, draft_only=False):
    denials = ", ".join(
        json.dumps(path.as_posix(), ensure_ascii=False) + '="deny"'
        for path in sorted(set(protected_paths))
    )
    overrides = (
        'approval_policy="never"', 'approvals_reviewer="user"', 'windows.sandbox="mxc"',
        f'default_permissions="{PROFILE}"', f'permissions.{PROFILE}.extends=":read-only"',
        f'permissions.{PROFILE}.filesystem={{ {denials} }}', f"permissions.{PROFILE}.network.enabled=false",
        'web_search="disabled"', 'cli_auth_credentials_store="file"', "analytics.enabled=false", "mcp_servers={}",
    )
    if draft_only:
        overrides += (
            "features.shell_tool=false", "features.multi_agent_v2=false", "features.apps=false",
            "features.plugins=false", "features.browser_use=false", "features.computer_use=false",
            "features.code_mode=false", "features.in_app_browser=false",
        )
    args = ["app-server", "--listen", "stdio://"]
    for value in overrides:
        args.extend(("-c", value))
    owned = await launch_owned(executable, args, workspace, agent_environment(home))
    wire = CodexWire(owned.process.stdout, owned.process.stdin)
    try:
        await wire.initialize()
        yield AgentSession(wire, workspace)
        owned.process.stdin.close()
        with suppress(TimeoutError):
            await asyncio.wait_for(owned.process.wait(), 3)
    finally:
        try:
            await wire.close()
        finally:
            await owned.close()


def _response_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise RuntimeError("CODEX_INVALID_ID")
    return value


@dataclass(frozen=True)
class AgentResult:
    status: str
    text: str
    subagents: int


class AgentSession:
    def __init__(self, wire, workspace):
        self.wire = wire
        self.workspace = workspace
        self.thread_id = None
        self.turn_id = None

    def _scope(self):
        return {"cwd": str(self.workspace), "permissions": PROFILE, **_POLICY}

    async def open(self, thread_id=None, *, ephemeral=False):
        if self.turn_id is not None:
            raise RuntimeError("CODEX_TURN_ACTIVE")
        self.thread_id = None
        if thread_id is None:
            response = await self.wire.request("thread/start", self._scope() | {"ephemeral": ephemeral})
        else:
            response = await self.wire.request("thread/resume", self._scope() | {"threadId": _response_id(thread_id)})
        if response.get("activePermissionProfile") != {"id": PROFILE, "extends": ":read-only"}:
            raise RuntimeError("CODEX_PROFILE_MISMATCH")
        if ephemeral and response["thread"].get("ephemeral") is not True:
            raise RuntimeError("CODEX_THREAD_NOT_EPHEMERAL")
        cwd = response.get("cwd")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or Path(cwd) != self.workspace:
            raise RuntimeError("CODEX_WORKSPACE_MISMATCH")
        if any(response.get(field) != value for field, value in _POLICY.items()):
            raise RuntimeError("CODEX_APPROVAL_POLICY_MISMATCH")
        accepted_id = _response_id(response["thread"]["id"])
        if thread_id is not None and thread_id != accepted_id:
            raise RuntimeError("CODEX_THREAD_MISMATCH")
        self.thread_id = accepted_id
        return accepted_id

    async def start(self, text, *, use_subagents=False):
        if self.thread_id is None:
            raise RuntimeError("CODEX_SESSION_NOT_OPEN")
        if self.turn_id is not None:
            raise RuntimeError("CODEX_TURN_ACTIVE")
        image = text.image if isinstance(text, ImageDraft) else None
        if isinstance(text, ImageDraft):
            text = text.text
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 12000:
            raise ValueError("CODEX_TASK_INVALID")
        if use_subagents:
            text = ("Use the built-in Codex subagent tool for independent read-only research. "
                    "Wait for the subagents and summarize their results.\n\n" + text)
        inputs = [{"type": "text", "text": text}]
        if image is not None:
            if (use_subagents or not isinstance(image, bytes) or len(image) > 512 * 1024
                    or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9")):
                raise ValueError("CODEX_IMAGE_INVALID")
            inputs.append({"type": "image", "url": "data:image/jpeg;base64," + b64encode(image).decode("ascii")})
        response = await self.wire.request("turn/start", self._scope() | {
            "threadId": self.thread_id, "input": inputs,
        })
        self.turn_id = _response_id(response["turn"]["id"])

    async def wait(self, *, timeout=300):
        if self.turn_id is None:
            raise RuntimeError("CODEX_NO_TURN")
        final_text = ""
        subagents = set()
        async with asyncio.timeout(timeout):
            while True:
                event = await self.wire.next_event()
                data = event["params"]
                if data.get("threadId") != self.thread_id:
                    continue
                if event["method"] == "turn/completed":
                    turn = data.get("turn")
                    if isinstance(turn, dict) and turn.get("id") == self.turn_id:
                        self.turn_id = None
                        status = turn.get("status")
                        if status not in {"completed", "interrupted", "failed"}:
                            raise RuntimeError("CODEX_TURN_STATUS_INVALID")
                        return AgentResult(status, final_text if status == "completed" else "", len(subagents))
                    continue
                if data.get("turnId") != self.turn_id or not isinstance(data.get("item"), dict):
                    continue
                item = data["item"]
                if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
                    if isinstance(item.get("text"), str):
                        final_text = item["text"][:3200]
                elif (
                    item.get("type") == "collabAgentToolCall" and item.get("tool") == "spawnAgent"
                    and item.get("status") == "completed" and isinstance(item.get("receiverThreadIds"), list)
                ):
                    subagents.update(value for value in item["receiverThreadIds"] if isinstance(value, str))
                elif item.get("type") == "subAgentActivity" and item.get("kind") == "started":
                    child = item.get("agentThreadId")
                    if isinstance(child, str) and child and child != self.thread_id:
                        subagents.add(child)

    async def interrupt(self):
        if self.turn_id is None:
            return False
        await self.wire.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})
        return True
