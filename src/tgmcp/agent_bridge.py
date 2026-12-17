import asyncio
import json
import os
import re
import subprocess
from collections import deque
from contextlib import suppress
from pathlib import Path

from .agent_process import agent_environment
from .agent_session import open_agent
from .approval_window import _visible
from .policy.engine import PolicyEngine

TASK_STARTED = object()
_MAX_QUEUED_TASKS = 100
_QUEUE_FULL = f"В очереди уже {_MAX_QUEUED_TASKS} сообщений. Подожди ближайший ответ."


def _configuration(store, executable, workspace):
    if not executable.is_absolute() or not workspace.is_absolute():
        raise ValueError("AGENT_PATH_NOT_ABSOLUTE")
    executable, workspace = executable.resolve(strict=True), workspace.resolve(strict=True)
    if executable.name.lower() != "codex.exe" or not executable.is_file():
        raise ValueError("CODEX_EXECUTABLE_INVALID")
    if not workspace.is_dir() or workspace == workspace.parent:
        raise ValueError("AGENT_WORKSPACE_INVALID")
    protected = {store.path.parent}
    if account_home := os.environ.get("USERPROFILE"):
        protected.update(Path(account_home) / name for name in (".t3", ".codex"))
    if (operator_codex_home := os.environ.get("CODEX_HOME")) and Path(operator_codex_home).is_absolute():
        protected.add(Path(operator_codex_home))
    protected = {path.resolve() for path in protected}
    if any(workspace.is_relative_to(path) or path.is_relative_to(workspace) for path in protected):
        raise ValueError("AGENT_WORKSPACE_PROTECTED")
    return executable, workspace, protected


def configure_agent(store, executable, workspace):
    executable, workspace, _ = _configuration(store, executable, workspace)
    record = json.dumps([str(executable), str(workspace)])
    with store.transaction(immediate=True) as db:
        db.execute(
            """INSERT INTO settings(key, value) VALUES ('agent_configuration', ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (record,),
        )
    home = store.path.parent / "agent-home"
    home.mkdir(exist_ok=True)
    return home


def _load_setup(store):
    with store.transaction() as db:
        record = db.execute("SELECT value FROM settings WHERE key = 'agent_configuration'").fetchone()
    if record is None:
        return None
    executable, workspace, protected = _configuration(store, *map(Path, json.loads(record[0])))
    home = (store.path.parent / "agent-home").resolve()
    if home.parent != store.path.parent:
        raise RuntimeError("AGENT_HOME_INVALID")
    return executable, workspace, home, protected


def configured_bridge(store):
    setup = _load_setup(store)
    if setup is None:
        return None
    return AgentBridge(store, setup[1], lambda: open_agent(*setup),
                       draft_factory=lambda: open_agent(*setup, draft_only=True))


def login_agent(store, *, device_auth=False):
    setup = _load_setup(store)
    if setup is None:
        raise RuntimeError("AGENT_SETUP_REQUIRED")
    executable, workspace, home, _ = setup
    args = [str(executable), "login", "-c", 'cli_auth_credentials_store="file"']
    if device_auth:
        args.append("--device-auth")
    return subprocess.run(args, cwd=workspace, env=agent_environment(home), check=False).returncode


class AgentBridge:
    def __init__(self, store, workspace, session_factory, *, draft_factory=None):
        self.store = store
        self.workspace = workspace
        self.session_factory = session_factory
        self.draft_factory = draft_factory if draft_factory is not None else session_factory
        self.policy = PolicyEngine(store)
        self.selected = {}
        self.work = None
        self.session = None
        self.pending = deque()

    async def command(self, owner, text, report, *, active=lambda: True, group_reply=None,
                      draft_only=False, draft_delivery=None, draft_prepare=None):
        name, _, arg = text.strip().partition(" ")
        if name == "/sessions":
            rows = self._sessions(owner)
            return "Сессии Codex\n" + " · ".join(f"#{row['id']}" for row in rows) if rows else "Сессий Codex пока нет."
        busy = self.work is not None and not self.work.done()
        if busy and name in {"/new", "/use"}:
            return "Codex уже выполняет задачу. Доступны /interrupt и /stop."
        if name == "/new" and not arg:
            self.selected[owner] = None
            return "Следующее поручение откроет новую сессию."
        if name == "/use":
            return self._select(owner, arg.strip())
        if name == "/interrupt" and not arg:
            if self.session is not None and await self.session.interrupt():
                return "Запрос остановки хода принят."
            return "Нет активного хода Codex."
        if name not in {"/ask", "/agents"}:
            return None
        if not arg.strip() or len(arg.encode("utf-8")) > 12000:
            return "Добавь текст задачи после команды."
        if self.policy.killswitch_active():
            return "Доступ остановлен. Для продолжения отправь /resume."
        if busy and group_reply is not None:
            return "Codex занят. Повтори вызов из группы после текущего ответа."

        async def execute():
            selected = None
            if not (draft_only or group_reply is not None):
                rows = self._sessions(owner) if owner not in self.selected else ()
                selected = self.selected.get(owner, rows[0]["thread_id"] if rows else None)
            await self._execute(owner, selected, arg, name == "/agents", report, active,
                                group_reply=group_reply, draft_only=draft_only, draft_delivery=draft_delivery,
                                draft_prepare=draft_prepare)

        return self._enqueue(execute, active, show_typing=True)

    def enqueue_reply(self, answer, report, *, active):
        async def reply():
            try:
                text = await answer()
            except Exception:  # noqa: BLE001
                text = "Не удалось подготовить ответ."
            if active() and not self.policy.killswitch_active():
                with suppress(Exception):
                    await report(text)

        return self._enqueue(reply, active)

    def _enqueue(self, execute, active, *, show_typing=False):
        if len(self.pending) >= _MAX_QUEUED_TASKS:
            return _QUEUE_FULL
        self.pending.append((execute, active))
        if self.work is None or self.work.done():
            self.work = asyncio.create_task(self._drain())
            if show_typing:
                return TASK_STARTED
        return None

    async def stop(self):
        self.pending.clear()
        if self.work is not None:
            self.work.cancel()
            await asyncio.gather(self.work, return_exceptions=True)

    async def _drain(self):
        try:
            while self.pending and not self.policy.killswitch_active():
                execute, active = self.pending.popleft()
                if active():
                    await execute()
        finally:
            self.pending.clear()

    def _sessions(self, owner):
        with self.store.transaction() as db:
            return db.execute(
                """SELECT id, thread_id FROM agent_sessions
                   WHERE owner_id=? AND workspace=? ORDER BY id DESC LIMIT 12""",
                (owner, str(self.workspace)),
            ).fetchall()

    def _select(self, owner, selector):
        if not re.fullmatch(r"[1-9][0-9]{0,8}", selector):
            return "Укажи номер сессии из /sessions."
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT thread_id FROM agent_sessions WHERE id=? AND owner_id=? AND workspace=?",
                (int(selector), owner, str(self.workspace)),
            ).fetchone()
        if row is None:
            return "Сессия недоступна."
        self.selected[owner] = row["thread_id"]
        return f"Выбрана сессия #{selector}."

    async def _execute(self, owner, selected, text, subagents, report, active, *, group_reply=None, draft_only=False,
                       draft_delivery=None, draft_prepare=None):
        try:
            if draft_prepare is not None:
                text = await draft_prepare()
                if text is None:
                    return
            factory = self.draft_factory if draft_only else self.session_factory
            async with factory() as session:
                self.session = session
                ephemeral = group_reply is not None or draft_only
                thread = await session.open(ephemeral=True) if ephemeral else await session.open(selected)
                if not active() or self.policy.killswitch_active():
                    return
                await session.start(text, use_subagents=subagents)
                result = await self._wait(session)
                if (draft_delivery is not None and group_reply is None and result.status == "completed"
                        and (draft := result.text.strip())):
                    if active() and not self.policy.killswitch_active():
                        await draft_delivery(draft)
                    return
            if result.status == "completed" and (deliver := group_reply or draft_delivery) is not None:
                if not active() or self.policy.killswitch_active():
                    return
                draft = result.text.strip()
                answer = await deliver(draft) if draft else "Codex не подготовил черновик."
            elif result.status == "completed":
                if not draft_only:
                    with self.store.transaction(immediate=True) as db:
                        db.execute(
                            """INSERT INTO agent_sessions(owner_id,workspace,thread_id) VALUES (?,?,?)
                               ON CONFLICT(thread_id) DO NOTHING""",
                            (owner, str(self.workspace), thread),
                        )
                    self.selected[owner] = thread
                answer = f"Субагентов запущено · {result.subagents}\n\n" if subagents else ""
                answer += _visible(result.text) or "Codex завершил ход без итогового сообщения."
                answer = answer.encode("utf-16-le", errors="replace")[:7500].decode("utf-16-le", errors="ignore")
            else:
                answer = "Ход остановлен." if result.status == "interrupted" else "Ход Codex завершился ошибкой."
        except Exception:  # noqa: BLE001
            # RPC errors may contain local paths or credentials.
            answer = "Codex не выполнил задачу. Проверь локальную настройку и вход Codex."
        finally:
            self.session = None
        if answer and active() and not self.policy.killswitch_active():
            with suppress(Exception):
                await report(answer)

    async def _wait(self, session):
        turn = asyncio.create_task(session.wait())
        try:
            while not turn.done():
                await asyncio.wait({turn}, timeout=.25)
                if self.policy.killswitch_active():
                    raise asyncio.CancelledError
            return turn.result()
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
