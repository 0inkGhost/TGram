import asyncio
import json
import re
import ssl
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from secrets import token_hex
from time import monotonic, time

from .business_media import photo_preview
from .control_bot import ControlBot
from .owner_chat import OwnerChatReplies


def create_bot(token, *, windows_trust=False):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession

    if not windows_trust:
        return Bot(token)
    session = AiohttpSession()
    # aiogram defaults to certifi. A configured Windows trust store may also include local interception CAs.
    session._connector_init["ssl"] = ssl.create_default_context()
    return Bot(token, session=session)


def bot_error_status(error):
    from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
    from aiohttp import ClientConnectorCertificateError

    if isinstance(error, TelegramUnauthorizedError):
        return "credentials"
    if isinstance(error, TelegramConflictError):
        return "conflict"
    cause = getattr(error, "original", None) or error.__cause__
    if isinstance(cause, (ClientConnectorCertificateError, ssl.SSLCertVerificationError)):
        return "certificate"
    return "retrying"


class BotSettings:
    def __init__(self, cipher):
        self.cipher = cipher
        self.store = cipher.store

    def configure(self, owner_id, token, *, windows_trust=False):
        if type(owner_id) is not int or not 0 < owner_id < 2**52:
            raise ValueError("INVALID_BOT_OWNER")
        if not re.fullmatch(r"[1-9][0-9]{4,19}:[A-Za-z0-9_-]{30,100}", token):
            raise ValueError("INVALID_BOT_TOKEN")
        revision = token_hex(12)
        with self.store.transaction(immediate=True) as db:
            self.cipher.vault.set_password(self.cipher.service, "telegram-bot", json.dumps([revision, token]))
            db.executemany(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (("bot_owner", str(owner_id)), ("bot_revision", revision),
                 ("bot_enabled", "0"), ("bot_approvals", "0"),
                 ("bot_autoreply_generation", ""),
                 ("bot_windows_trust", "1" if windows_trust else "0")),
            )

    def snapshot(self):
        with self.store.transaction() as db:
            values = dict(db.execute(
                """SELECT key, value FROM settings WHERE key IN
                   ('bot_owner','bot_revision','bot_enabled','bot_approvals','bot_windows_trust')"""
            ))
        return (int(values.get("bot_owner", "0")), values.get("bot_revision"),
                values.get("bot_enabled") == "1", values.get("bot_approvals") == "1",
                values.get("bot_windows_trust") == "1")

    def set_enabled(self, enabled, approvals):
        with self.store.transaction(immediate=True) as db:
            if enabled and db.execute("SELECT 1 FROM settings WHERE key = 'bot_revision'").fetchone() is None:
                raise ValueError("BOT_SETUP_REQUIRED")
            db.executemany(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (("bot_enabled", "1" if enabled else "0"), ("bot_approvals", "1" if enabled and approvals else "0")),
            )
            if not enabled:
                db.execute("UPDATE settings SET value = '' WHERE key = 'bot_autoreply_generation'")

    def business_autoreply(self):
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'bot_autoreply_generation'").fetchone()
        return bool(row and row["value"])

    def set_business_autoreply(self, enabled):
        with self.store.transaction(immediate=True) as db:
            if enabled and not db.execute(
                """SELECT 1 FROM accounts
                   WHERE CAST(id AS TEXT) = (SELECT value FROM settings WHERE key = 'bot_owner')
                     AND status IN ('ready','online') AND read_only = 0
                     AND EXISTS (SELECT 1 FROM settings WHERE key = 'bot_enabled' AND value = '1')"""
            ).fetchone():
                raise ValueError("BUSINESS_AUTOREPLY_ACCOUNT_UNAVAILABLE")
            db.execute(
                """INSERT INTO settings(key, value) VALUES ('bot_autoreply_generation', ?)
                   ON CONFLICT(key) DO UPDATE SET value = CASE
                       WHEN settings.value <> '' AND excluded.value <> '' THEN settings.value
                       ELSE excluded.value END""",
                (token_hex(16) if enabled else "",),
            )

    def token_for(self, revision):
        record = self.cipher.vault.get_password(self.cipher.service, "telegram-bot")
        stored_revision, token = json.loads(record) if record else (None, None)
        return token if stored_revision == revision else None


class TelegramBotTransport:
    def __init__(self, bot):
        self.bot = bot

    async def typing(self, chat_id):
        await self.bot.send_chat_action(chat_id, action="typing", request_timeout=3)

    async def preview_photo(self, message, eligible):
        return await photo_preview(self.bot, message, eligible)

    async def send_photo(self, chat_id, image, *, reply_to):
        from aiogram.types import BufferedInputFile, ReplyParameters

        result = await self.bot.send_photo(
            chat_id, BufferedInputFile(image, filename="photo.jpg"),
            reply_parameters=ReplyParameters(message_id=reply_to), request_timeout=10,
        )
        if result.chat.id != chat_id or result.message_id <= 0 or not result.photo:
            raise RuntimeError("TELEGRAM_SEND_RECEIPT_UNCERTAIN")

    async def send_as_owner(self, connection_id, chat_id, reply_to, text):
        from aiogram.types import LinkPreviewOptions, ReplyParameters

        result = await self.bot.send_message(
            chat_id, text, business_connection_id=connection_id,
            reply_parameters=ReplyParameters(message_id=reply_to),
            link_preview_options=LinkPreviewOptions(is_disabled=True), request_timeout=8,
        )
        if result.chat.id != chat_id or result.message_id <= 0:
            raise RuntimeError("TELEGRAM_SEND_RECEIPT_UNCERTAIN")

    async def send(self, chat_id, text, *, buttons=None, reply_to=None):
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.types import (
            InlineKeyboardButton,
            InlineKeyboardMarkup,
            LinkPreviewOptions,
            ReplyParameters,
        )

        markup = None
        if buttons:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=label, callback_data=callback) for label, callback in buttons
            ]])
        reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
        for attempt in range(4):
            try:
                message = await self.bot.send_message(
                    chat_id, text, reply_markup=markup, reply_parameters=reply,
                    link_preview_options=LinkPreviewOptions(is_disabled=True), request_timeout=8,
                )
                break
            except TelegramRetryAfter as error:
                if reply is None or attempt == 3:
                    raise
                await asyncio.sleep(error.retry_after)
        return message.message_id

    async def answer(self, identity, text):
        await self.bot.answer_callback_query(identity, text=text, request_timeout=5)

    async def clear(self, chat_id, message_id):
        await self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id,
                                                 reply_markup=None, request_timeout=5)


@dataclass
class BotPollCursor:
    not_before: int = field(default_factory=lambda: int(time()))
    offset: int | None = None
    last_update: float = field(default_factory=monotonic)


class BotRuntime:
    def __init__(self, settings, agent=None, *, voice_transcriber=None):
        self.settings = settings
        self.agent = agent
        self.voice_transcriber = voice_transcriber
        self.owner_writer = None
        self.style_profiles = None
        self.controller = None
        self.status = "disabled"

    async def approve(self, intent, respond, pending):
        controller = self.controller
        if controller is None or not self.settings.snapshot()[3]:
            return
        await controller.approve(intent, respond, lambda: pending() and self.settings.snapshot()[3])

    async def run(self):
        activation = None
        cursor = None
        while True:
            owner, revision, enabled, _, windows_trust = self.settings.snapshot()
            if not enabled or not revision or not owner:
                activation = cursor = None
                self.status = "disabled"
                await asyncio.sleep(.5)
                continue

            def active(owner=owner, revision=revision):
                return self.settings.snapshot()[:3] == (owner, revision, True)

            if activation != (owner, revision):
                activation = (owner, revision)
                cursor = BotPollCursor()
            try:
                self.status = "connecting"
                token = self.settings.token_for(revision)
                if not token:
                    self.status = "credentials"
                    await asyncio.sleep(5)
                    continue
                async with create_bot(token, windows_trust=windows_trust) as bot:
                    groups = None
                    identity = await bot.get_me(request_timeout=10) if self.owner_writer is not None else None
                    username = identity.username if identity is not None else None
                    if username:
                        groups = OwnerChatReplies(self.settings.store, self.owner_writer, username)
                    await self._poll(bot, owner, active, cursor=cursor, group_replies=groups, bot_username=username)
            except Exception as error:  # noqa: BLE001
                # Upstream exception messages can include the request URL.
                self.controller = None
                self.status = bot_error_status(error)
                await asyncio.sleep(5)
            finally:
                self.controller = None

    async def _poll(self, bot, owner, active, *, cursor=None, group_replies=None, bot_username=None):
        if cursor is None:
            cursor = BotPollCursor()
        polling = True
        handler = ControlBot(self.settings.store, owner, TelegramBotTransport(bot), agent=self.agent,
                             not_before=cursor.not_before, group_replies=group_replies,
                             active=lambda: polling and active(), style_profiles=self.style_profiles,
                             bot_username=bot_username, voice_transcriber=self.voice_transcriber)
        try:
            while active():
                # Telegram may restart its update sequence after a week of inactivity.
                if monotonic() - cursor.last_update >= 6 * 24 * 60 * 60:
                    cursor.offset = None
                updates = await bot.get_updates(offset=cursor.offset, timeout=8, request_timeout=12,
                                                allowed_updates=["message", "callback_query", "guest_message",
                                                                 "business_message"])
                self.controller = handler
                self.status = "connected"
                for update in updates:
                    if cursor.offset is not None and update.update_id < cursor.offset:
                        continue
                    cursor.offset = update.update_id + 1
                    cursor.last_update = monotonic()
                    with suppress(Exception):
                        if getattr(update, "guest_message", None) is not None:
                            await handler.guest_message(update.guest_message)
                        elif getattr(update, "business_message", None) is not None:
                            await handler.business_message(
                                update.business_message, partial(bot.get_business_connection, request_timeout=5),
                            )
                        elif update.message is not None:
                            await handler.message(update.message)
                        elif update.callback_query is not None:
                            await handler.callback(update.callback_query)
        finally:
            polling = False
            self.controller = None
