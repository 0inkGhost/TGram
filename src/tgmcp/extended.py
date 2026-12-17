"""Opt-in tools. Existing clients retain their original surface and access."""

import asyncio
import inspect
import json
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field
from telethon import errors, types, utils

from .contact_book import contact_denial
from .read import ToolDenied
from .write import WriteIntent, _chat_id

AccountName = Annotated[str, Field(min_length=1, max_length=64)]
LEVELS = ("off", "read", "write", "full")
REQUIRED = {"read": 1, "manage": 2, "send": 2, "delete": 3}


def _restricted(store, db, cid):
    return any(
        scope(db, cid) is not None
        for scope in (
            store._search_account,
            store._bound_history_scope,
            store._public_scope,
            store._owner_scope,
        )
    )


def configure_access(store, cid, aid, level):
    """Owner CLI only. Never adds destinations or changes an existing rule."""
    if level not in LEVELS or type(cid) is not int or type(aid) is not int:
        raise ValueError("INVALID_TOOL_ACCESS")
    with store.transaction(immediate=True) as db:
        if (
            _restricted(store, db, cid)
            or not db.execute(
                "SELECT 1 FROM clients c JOIN accounts a ON a.id=? WHERE c.id=? AND c.blocked=0",
                (aid, cid),
            ).fetchone()
        ):
            raise ValueError("RESTRICTED_CLIENT_OR_ACCOUNT")
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
            (f"extended:{cid}:{aid}", level),
        )
        if level != "full":
            db.execute("DELETE FROM settings WHERE key=?", (f"live:{cid}:{aid}",))
        for action in ("manage", "delete"):
            if LEVELS.index(level) >= REQUIRED[action]:
                db.execute(
                    "INSERT OR IGNORE INTO rules(client_id,account_id,action,mode) VALUES(?,?,?,'ask')",
                    (cid, aid, action),
                )


def level_for(store, db, cid, aid=None):
    if _restricted(store, db, cid):
        return 0
    prefix = f"extended:{cid}:"
    rows = db.execute(
        "SELECT value FROM settings WHERE key GLOB ?",
        (prefix + ("*" if aid is None else str(aid)),),
    )
    return max((LEVELS.index(row[0]) for row in rows if row[0] in LEVELS), default=0)


@dataclass(frozen=True)
class Spec:
    action: str
    label: str
    func: object
    level: int


TOOLS = {}


def tool(action, label, *, full=False):
    def register(func):
        TOOLS[func.__name__] = Spec(action, label, func, 3 if full else REQUIRED[action])
        return func

    return register


class Session:
    def __init__(self, gateway, writer, cid, account, name, args):
        self.reader, self.writer, self.cid = gateway, writer, cid
        self.store, self.policy = gateway.store, gateway.policy
        self.account, self.name, self.args = account, name, args
        self.action = TOOLS[name].action
        self.aid = account.id
        self.sent = False
        self.request_id = self.digest = None
        chat = args.get("chat", args.get("to_chat", args.get("user", "me")))
        try:
            self.chat = _chat_id(chat, account)
        except ValueError:
            raise ToolDenied("NUMERIC_CHAT_REQUIRED") from None

    def guard(self, *, approved=False):
        with self.store.transaction() as db:
            if level_for(self.store, db, self.cid, self.aid) < TOOLS[self.name].level:
                raise ToolDenied("EXTENDED_ACCESS_DENIED")
            if self.policy.killswitch_generation(db) != self.generation:
                raise ToolDenied("KILLSWITCH_CHANGED")
            reason = self.policy.recheck_confirmation(
                db, self.cid, self.aid, "read", self.chat, approved=False
            )
            if reason:
                raise ToolDenied(reason)
            if self.action != "read":
                reason = self.policy.recheck_confirmation(
                    db,
                    self.cid,
                    self.aid,
                    self.action,
                    self.chat,
                    approved=approved,
                    record_id=self.decision.record_id,
                )
                if reason and not (
                    reason == "CONFIRMATION_REQUIRED"
                    and self.decision.kind == "ask"
                    and not approved
                ):
                    raise ToolDenied(reason)
                if self.name in {"save_draft", "edit_message"} and (
                    reason := contact_denial(db, self.aid, self.chat)
                ):
                    raise ToolDenied(reason)
        if self.policy.flood_wait(self.aid):
            raise ToolDenied("TELEGRAM_FLOOD_WAIT")

    async def exact(self, mid, *, own=False, peer=None, chat=None):
        msg = await self.client.get_messages(peer or self.peer, ids=mid)
        if not msg or msg.id != mid or msg.chat_id != (chat or self.chat) or msg.action:
            raise ToolDenied("MESSAGE_NOT_IN_CHAT")
        if own and (
            not msg.out or msg.sender_id != self.aid or msg.fwd_from or msg.via_bot_id
        ):
            raise ToolDenied("NOT_OWN_ORIGINAL")
        return msg

    async def approve(self, extra=None):
        if self.action == "read" or self.sent or self.digest:
            raise ToolDenied("INVALID_OPERATION")
        self.guard()
        summary = {"operation": TOOLS[self.name].label, **self.args}
        if extra is not None:
            summary["current"] = extra
        value = json.dumps(summary, ensure_ascii=False, indent=2)
        if len(value.encode("utf-16-le")) > 30000:
            raise ToolDenied("APPROVAL_TOO_LONG")
        intent = WriteIntent(
            self.name,
            self.cid,
            self.aid,
            self.account.label,
            self.chat,
            self.title,
            value,
            self.args.get("message_id"),
        )
        self.digest = intent.digest()
        if self.decision.kind == "ask":
            timeout = self.store.confirmation_seconds(default=self.writer.timeout)
            self.request_id = self.writer.confirmations.begin(
                self.decision, self.digest, timeout=timeout
            )
            await self.writer._ask(self.request_id, self.digest, intent, timeout)

    def commit(self):
        if self.sent or not self.digest or self.action == "read":
            raise ToolDenied("INVALID_OPERATION")
        if self.decision.kind != "ask" or not self.request_id:
            raise ToolDenied("CONFIRMATION_REQUIRED")
        self.guard(approved=True)
        if self.request_id and not self.writer.confirmations.consume(
            self.request_id, self.digest
        ):
            raise ToolDenied("CONFIRMATION_UNAVAILABLE")
        self.sent = True

    async def apply(self, request, status, extra=None):
        await self.approve(extra)
        self.commit()
        result = await self.client(request)
        if result is False:
            raise ToolDenied("TELEGRAM_NOT_APPLIED")
        return {"status": status}

    async def read_events(self):
        result = await TOOLS[self.name].func(self, **self.args)
        self.guard()
        self.store.finish_audit(self.decision.record_id, ok=True)
        return result

    async def run(self):
        with self.store.transaction() as db:
            self.generation = self.policy.killswitch_generation(db)
            allowed = (
                level_for(self.store, db, self.cid, self.aid) >= TOOLS[self.name].level
            )
        if not allowed or (self.action != "read" and self.writer is None):
            self.store.audit(
                self.name,
                "deny",
                client_id=self.cid,
                action=self.action,
                reason="EXTENDED_ACCESS_DENIED",
            )
            raise ToolDenied("EXTENDED_ACCESS_DENIED")
        from .scheduling import delivery

        try:
            when = delivery(self.args.get("schedule_at"))
        except ToolDenied as error:
            self.store.audit(
                self.name,
                "deny",
                client_id=self.cid,
                account_id=self.aid,
                action=self.action,
                reason=str(error),
            )
            raise
        self.decision = dec = self.policy.check(
            self.cid,
            self.aid,
            self.action,
            self.name,
            chat_id=self.chat,
            force_confirmation=True,
            delivery_at=int(when.timestamp()) if when else None,
            units=len(self.args["message_ids"])
            if self.name == "forward_messages"
            else 1,
        )
        if dec.kind == "deny":
            raise ToolDenied(dec.reason)
        try:
            self.guard()
            async with asyncio.timeout(35):
                if self.name in {"get_events", "wait_for_events"}:
                    return await self.read_events()
                if self.action == "read" and self.chat == self.aid:
                    self.client = await self.reader.telegram._client(self.account)
                    self.peer = types.InputPeerSelf()
                else:
                    (
                        self.title,
                        (self.client, self.peer),
                    ) = await self.reader.telegram.prepare_write(
                        self.account, self.chat
                    )
                    if (
                        not isinstance(self.peer, types.InputPeerSelf)
                        and utils.get_peer_id(self.peer) != self.chat
                    ):
                        raise ToolDenied("TELEGRAM_CHAT_MISMATCH")
                    if (
                        isinstance(self.peer, types.InputPeerSelf)
                        and self.chat != self.aid
                    ):
                        raise ToolDenied("TELEGRAM_CHAT_MISMATCH")
                self.identity = await self.client.get_me()
                if not self.identity or self.identity.id != self.aid:
                    raise ToolDenied("ACCOUNT_MISMATCH")
            self.guard()
            async with asyncio.timeout(250):
                result = await TOOLS[self.name].func(self, **self.args)
            if self.action == "read":
                self.guard()
        except (Exception, asyncio.CancelledError) as error:
            reason = (
                str(error)
                if isinstance(error, ToolDenied)
                else "TELEGRAM_OPERATION_FAILED"
            )
            if isinstance(error, errors.FloodWaitError):
                self.policy.retain_flood_wait(self.aid, max(1, error.seconds))
                reason = "TELEGRAM_FLOOD_WAIT"
            elif self.sent and not isinstance(error, errors.RPCError):
                reason = "TELEGRAM_RECEIPT_UNCERTAIN"
            elif isinstance(error, errors.RPCError):
                reason = type(error).__name__
            if self.request_id and not self.sent:
                self.writer.confirmations.cancel(self.request_id, self.digest, reason)
            self.store.finish_audit(
                dec.record_id,
                ok=None if reason == "TELEGRAM_RECEIPT_UNCERTAIN" else False,
                reason=reason,
            )
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ToolDenied(reason) from None
        self.store.finish_audit(dec.record_id, ok=True)
        return result


def register(server, writer, arguments):
    from . import telegram_tools  # noqa: F401

    def expose(name, spec):
        sig = inspect.signature(spec.func)
        params = [
            inspect.Parameter(
                "account", inspect.Parameter.KEYWORD_ONLY, annotation=AccountName
            )
        ]
        params.extend(
            p.replace(kind=inspect.Parameter.KEYWORD_ONLY)
            for p in list(sig.parameters.values())[1:]
        )

        async def call(**kwargs):
            state = server.get_context().request_context.request.state
            state.tool_dispatched = True
            account = server.gateway.resolve_account(kwargs.pop("account"))
            if account is None:
                server.gateway.store.audit(
                    name,
                    "deny",
                    client_id=state.client_id,
                    action=spec.action,
                    reason="ACCOUNT_NOT_FOUND",
                )
                raise ToolDenied("ACCOUNT_NOT_FOUND")
            return await Session(
                server.gateway, writer, state.client_id, account, name, kwargs
            ).run()

        call.__signature__ = inspect.Signature(params, return_annotation=dict[str, Any])
        call.__name__ = name
        arguments[name] = {p.name for p in params}
        server.add_tool(call, name=name, description=spec.func.__doc__ or spec.label)

    for name, spec in TOOLS.items():
        if writer is not None or spec.action == "read":
            expose(name, spec)
