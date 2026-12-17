import asyncio
import json
import re
from dataclasses import dataclass
from hashlib import sha256

from telethon.errors import FloodWaitError

from .policy.confirm import ConfirmationStore
from .read import ToolDenied
from .saved_posts import SavedPost, read_attachment, validate_post

WRITE_TOOLS = {"send_message", "send_reaction", "send_saved_post", "edit_saved_post"}


@dataclass(frozen=True)
class WriteIntent:
    tool: str
    client_id: int
    account_id: int
    account_label: str
    chat_id: int
    chat_title: str
    value: str
    message_id: int | None
    post_id: int | None = None
    owner_topic: int | None = None

    def digest(self):
        parts = (self.tool, self.client_id, self.account_id, self.chat_id, self.value, self.message_id)
        if self.post_id is not None:
            parts += (self.post_id,)
        if self.owner_topic is not None:
            parts += ("owner-chat", self.owner_topic)
        return sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


class WriteGateway:
    def __init__(self, reader, owner, *, timeout=60):
        self.reader = reader
        self.store = reader.store
        self.policy = reader.policy
        self.confirmations = ConfirmationStore(self.store)
        self.owner = owner
        self.timeout = timeout
        self.saved_post_lock = asyncio.Lock()

    async def send_message(self, client, account, chat, text, reply_to=None):
        return await self._submit(client, account, chat, "send_message", text, reply_to)

    async def send_reaction(self, client, account, chat, message_id, emoji):
        return await self._submit(client, account, chat, "send_reaction", emoji, message_id)

    async def send_saved_post(self, client_id, account, text, entities, attachment):
        return await self._saved_post(client_id, account, text, entities, attachment)

    async def edit_saved_post(self, client_id, account, message_id, expected_text, text, entities):
        return await self._saved_post(client_id, account, text, entities, None,
                                      message_id=message_id, expected_text=expected_text, editing=True)

    async def _saved_post(self, client_id, account, text, entities, attachment, *, message_id=None,
                          expected_text=None, editing=False):
        # Account must be explicit; the destination is always that account's own ID.
        tool = "edit_saved_post" if editing else "send_saved_post"
        profile = self.reader.resolve_account(account) if account else None
        try:
            formatted = validate_post(text, entities, attachment)
            if editing and (type(message_id) is not int or not 0 < message_id <= 2147483647
                            or not isinstance(expected_text, str) or len(expected_text.encode("utf-16-le")) > 2048
                            or len(text.encode("utf-16-le")) > 2048):
                raise ToolDenied("INVALID_POST_ARGUMENTS")
        except (ToolDenied, UnicodeError):
            self.store.audit(tool, "deny", client_id=client_id,
                             action="send", reason="INVALID_POST_ARGUMENTS")
            raise ToolDenied("INVALID_POST_ARGUMENTS") from None
        account_id = profile.id if profile else None
        decision = self.policy.check(client_id, account_id, "send", tool, chat_id=account_id, reply_to=message_id)
        if decision.kind not in {"allow", "ask"}:
            raise ToolDenied(decision.reason or "CONFIRMATION_REQUIRED")
        request_id = digest = None
        send_started = False
        try:
            if self.saved_post_lock.locked():
                raise ToolDenied("SAVED_POST_BUSY")
            async with self.saved_post_lock:
                with self.store.transaction() as db:
                    stop_generation = self.policy.killswitch_generation(db)

                def check_edit_read():
                    if not editing:
                        return
                    with self.store.transaction() as db:
                        if self.store._public_scope(db, client_id) or self.store._owner_scope(db, client_id):
                            raise ToolDenied("SAVED_POST_SCOPE_DENIED")
                        reason = self.policy.recheck_confirmation(db, client_id, account_id, "read", account_id,
                                                                  approved=False)
                        if reason is None and self.policy.killswitch_generation(db) != stop_generation:
                            reason = "SAVED_POST_STOPPED"
                    if reason:
                        raise ToolDenied(reason)

                asset = None if attachment is None else await asyncio.to_thread(
                    read_attachment, self.store.path.parent / "post-outbox", attachment)
                telegram = self.reader.telegram
                check_edit_read()
                async with asyncio.timeout(30):
                    title, target = await telegram.prepare_write(profile, account_id)
                    check_edit_read()
                    existing = (await telegram.read_saved_media(target, account_id, message_id, expected_text)
                                if editing else None)
                    check_edit_read()
                post = SavedPost(text, formatted, asset, existing)
                preview = post.approval_text()
                if len(json.dumps(preview, ensure_ascii=True)) > 40000:
                    raise ToolDenied("POST_APPROVAL_TOO_LONG")
                intent = WriteIntent(tool, client_id, account_id, profile.label,
                                     account_id, title, preview, message_id)
                digest = intent.digest()
                if decision.kind == "ask":
                    timeout = self.store.confirmation_seconds(default=self.timeout)
                    request_id = self.confirmations.begin(decision, digest, timeout=timeout)
                    await self._ask(request_id, digest, intent, timeout)
                consumed = False

                def before_upload():
                    nonlocal consumed
                    if send_started:
                        raise ToolDenied("SAVED_POST_ALREADY_STARTED")
                    if not consumed:
                        if request_id is not None and not self.confirmations.consume(request_id, digest):
                            raise ToolDenied("CONFIRMATION_UNAVAILABLE")
                        consumed = True
                    recheck()

                def recheck():
                    with self.store.transaction(immediate=True) as db:
                        if self.store._public_scope(db, client_id) or self.store._owner_scope(db, client_id):
                            raise ToolDenied("SAVED_POST_SCOPE_DENIED")
                        if request_id is None:
                            reason = self.policy.recheck_saved_post_without_prompt(
                                db, client_id, account_id, account_id, record_id=decision.record_id)
                        else:
                            reason = self.policy.recheck_confirmation(db, client_id, account_id, "send", account_id,
                                                                      approved=True, record_id=decision.record_id)
                        if reason is None and self.policy.killswitch_generation(db) != stop_generation:
                            reason = "SAVED_POST_STOPPED"
                    if reason:
                        raise ToolDenied(reason)
                    check_edit_read()

                def before_send():
                    nonlocal send_started
                    before_upload()
                    send_started = True

                async with asyncio.timeout(180):
                    result = await telegram.publish_saved_post(target, intent, post, before_upload, before_send)
        except FloodWaitError as error:
            seconds = max(1, int(error.seconds))
            self.policy.retain_flood_wait(account_id, seconds)
            self._fail(decision, request_id, digest, "TELEGRAM_FLOOD_WAIT")
            return {"status": "rate_limited", "retry_after": seconds}
        except asyncio.CancelledError:
            if send_started:
                self.store.finish_audit(decision.record_id, ok=None, reason="TELEGRAM_SEND_RECEIPT_UNCERTAIN")
            else:
                self._fail(decision, request_id, digest, "WRITE_CANCELLED")
            raise
        except ToolDenied as error:
            if send_started:
                self.store.finish_audit(decision.record_id, ok=None, reason="TELEGRAM_SEND_RECEIPT_UNCERTAIN")
                raise ToolDenied("TELEGRAM_SEND_RECEIPT_UNCERTAIN") from None
            self._fail(decision, request_id, digest, str(error))
            raise
        except Exception:  # noqa: BLE001 - No upstream details, file paths, or retry on uncertain delivery.
            if send_started:
                self.store.finish_audit(decision.record_id, ok=None, reason="TELEGRAM_SEND_RECEIPT_UNCERTAIN")
                raise ToolDenied("TELEGRAM_SEND_RECEIPT_UNCERTAIN") from None
            self._fail(decision, request_id, digest, "TELEGRAM_WRITE_FAILED")
            raise ToolDenied("TELEGRAM_WRITE_FAILED") from None
        self.store.finish_audit(decision.record_id, ok=True)
        return {"status": "edited" if editing else "sent", "message_id": result}

    async def send_owner_reply(self, client, chat_id, topic_id, message_id, draft):
        with self.store.transaction() as db:
            scope = self.store._owner_scope(db, client)
        account_id = scope[0] if scope else None
        return await self._submit(client, account_id, str(chat_id), "send_message", draft, message_id,
                                  owner_topic=topic_id)

    async def reply_public_comment(self, client, comment_id, text):
        scope = self.store.public_scope(client)
        if scope is None:
            decision = self.policy.check(client, None, "send", "reply_public_comment")
            raise ToolDenied(decision.reason)
        account_id, channel, post_id = scope
        return await self._submit(client, account_id, str(channel), "reply_public_comment", text, comment_id,
                                  post_id=post_id)

    async def _submit(self, client_id, account, chat, tool, value, message_id, *, post_id=None, owner_topic=None):
        if post_id is not None or owner_topic is not None:
            profile = self.store.account(account) if account is not None else None
        else:
            profile = self.reader.resolve_account(account)
        try:
            chat_id = _chat_id(chat, profile)
            max_chars = {"send_message": 4096, "reply_public_comment": 1000, "send_reaction": 32}[tool]
            if not isinstance(value, str) or not value.strip() or len(value.encode("utf-16-le")) > 2 * max_chars:
                raise ValueError()
            if message_id is not None and (type(message_id) is not int or not 0 < message_id <= 2147483647):
                raise ValueError()
            if (tool != "send_message" or owner_topic is not None) and message_id is None:
                raise ValueError()
        except (ValueError, UnicodeError):
            self.store.audit(tool, "deny", client_id=client_id, reason="INVALID_ARGUMENTS", action="send")
            raise ToolDenied("INVALID_ARGUMENTS") from None
        decision = self.policy.check(client_id, profile.id if profile else None, "send", tool,
                                     chat_id=chat_id, public_post=post_id, reply_to=message_id,
                                     owner_topic=owner_topic)
        if decision.kind == "deny":
            if decision.reason == "TELEGRAM_FLOOD_WAIT":
                return {"status": "rate_limited", "retry_after": max(1, self.policy.flood_wait(profile.id))}
            raise ToolDenied(decision.reason)
        request_id = digest = None
        try:
            telegram = self.reader.telegram
            async with asyncio.timeout(30):
                if post_id is None:
                    title, target = await telegram.prepare_write(profile, chat_id)
                else:
                    title, target = await telegram.prepare_public_reply(profile, chat_id, post_id, message_id)
            intent = WriteIntent(tool, client_id, profile.id, profile.label, chat_id, title, value, message_id,
                                 post_id, owner_topic)
            digest = intent.digest()
            if decision.kind == "ask":
                timeout = self.store.confirmation_seconds(default=self.timeout)
                request_id = self.confirmations.begin(decision, digest, timeout=timeout)
                await self._ask(request_id, digest, intent, timeout)

            def before_send():
                if request_id is not None:
                    if not self.confirmations.consume(request_id, digest):
                        raise ToolDenied("CONFIRMATION_UNAVAILABLE")
                    if post_id is not None:
                        reason = self.policy.reserve_public_reply(
                            client_id, profile.id, chat_id, post_id, message_id, record_id=decision.record_id)
                        if reason:
                            raise ToolDenied(reason)
                    if owner_topic is not None:
                        reason = self.policy.reserve_owner_reply(
                            client_id, profile.id, chat_id, owner_topic, message_id, record_id=decision.record_id)
                        if reason:
                            raise ToolDenied(reason)
                    return
                if post_id is not None or owner_topic is not None:
                    raise ToolDenied("CONFIRMATION_REQUIRED")
                with self.store.transaction(immediate=True) as db:
                    reason = self.policy.recheck_confirmation(db, client_id, profile.id, "send", chat_id,
                                                              approved=False, record_id=decision.record_id)
                if reason:
                    raise ToolDenied(reason)

            async with asyncio.timeout(30):
                if post_id is None:
                    result = await telegram.publish(target, intent, before_send)
                else:
                    result = await telegram.publish_public_reply(target, intent, before_send)
        except FloodWaitError as error:
            seconds = max(1, int(error.seconds))
            self.policy.retain_flood_wait(profile.id, seconds)
            self._fail(decision, request_id, digest, "TELEGRAM_FLOOD_WAIT")
            return {"status": "rate_limited", "retry_after": seconds}
        except asyncio.CancelledError:
            self._fail(decision, request_id, digest, "WRITE_CANCELLED")
            raise
        except ToolDenied as error:
            self._fail(decision, request_id, digest, str(error))
            raise
        # Upstream errors may contain the body of the message.
        except Exception:  # noqa: BLE001
            self._fail(decision, request_id, digest, "TELEGRAM_WRITE_FAILED")
            raise ToolDenied("TELEGRAM_WRITE_FAILED") from None
        self.store.finish_audit(decision.record_id, ok=True)
        if tool == "send_reaction":
            return {"status": "reacted", "message_id": message_id}
        return {"status": "sent", "message_id": result}

    def _fail(self, decision, request_id, digest, reason):
        if request_id is not None:
            self.confirmations.cancel(request_id, digest, reason)
        self.store.finish_audit(decision.record_id, ok=False, reason=reason)

    async def _ask(self, request_id, digest, intent, timeout):
        def respond(approved):
            return self.confirmations.resolve(request_id, digest, approve=approved)

        def pending():
            return self.confirmations.status(request_id, digest) == "pending"

        try:
            async with asyncio.timeout(timeout):
                await self.owner(intent, respond, pending)
        except TimeoutError:
            self.confirmations.expire(request_id, digest)
            raise ToolDenied("CONFIRMATION_EXPIRED") from None
        except asyncio.CancelledError:
            self.confirmations.cancel(request_id, digest, "WRITE_CANCELLED")
            raise
        # An unavailable owner channel must cancel the pending request.
        except Exception:  # noqa: BLE001
            self.confirmations.cancel(request_id, digest, "WINDOWS_APPROVAL_UNAVAILABLE")
            raise ToolDenied("WINDOWS_APPROVAL_UNAVAILABLE") from None
        status = self.confirmations.status(request_id, digest)
        if status == "expired":
            raise ToolDenied("CONFIRMATION_EXPIRED")
        if status != "approved":
            self.confirmations.cancel(request_id, digest, "CONFIRMATION_UNAVAILABLE")
            raise ToolDenied("CONFIRMATION_UNAVAILABLE")


def _chat_id(chat, profile):
    if chat == "me":
        return profile.id if profile else None
    if not isinstance(chat, str) or not re.fullmatch(r"-?[1-9][0-9]{0,18}", chat):
        raise ValueError()
    value = int(chat)
    if not -(2**63) <= value < 2**63:
        raise ValueError()
    return value
