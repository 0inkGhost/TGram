"""Telegram operations for the optional extended MCP catalog. No direct credential access."""

import asyncio
import base64
from datetime import timedelta
from typing import Annotated, Literal

from pydantic import Field, StrictBool
from telethon import functions as F
from telethon import types as T
from telethon import utils

from .extended import tool
from .folders import FolderGateway
from .read import ToolDenied
from .scheduling import delivery, receipt, warning
from .telegram import message_view

Schedule = Annotated[str, Field(min_length=17, max_length=32)]

Peer = Annotated[str, Field(pattern=r"^(me|-?[1-9][0-9]{0,18})$")]
Mid = Annotated[int, Field(gt=0, le=2147483647, strict=True)]
Cursor = Annotated[int, Field(ge=0, le=2147483647, strict=True)]
Limit = Annotated[int, Field(ge=1, le=100, strict=True)]
Text = Annotated[str, Field(min_length=1, max_length=4096)]
Short = Annotated[str, Field(min_length=1, max_length=128)]
Ids = Annotated[list[Mid], Field(min_length=1, max_length=20)]


def public(entity):
    return {
        "id": str(utils.get_peer_id(entity)),
        "name": utils.get_display_name(entity),
        "username": getattr(entity, "username", None),
        "type": type(entity).__name__,
    }


@tool("read", "Свой профиль")
async def get_me(s):
    return public(s.identity)


@tool("read", "Диалоги")
async def list_chats(s, limit: Limit = 30):
    return {"chats": await s.reader.telegram.dialogs(s.account, limit, None)}


@tool("read", "Поиск чатов")
async def search_chats(s, query: Short, limit: Limit = 30):
    return {"chats": await s.reader.telegram.dialogs(s.account, limit, query)}


@tool("read", "Информация о чате")
async def get_chat(s, chat: Peer):
    return public(await s.client.get_entity(s.peer))


@tool("read", "Информация о пользователе")
async def get_user(s, user: Peer):
    person = await s.client.get_entity(s.peer)
    if not isinstance(person, T.User):
        raise ToolDenied("USER_REQUIRED")
    return public(person)


@tool("read", "Папки Telegram")
async def list_folders(s):
    return await FolderGateway(s.reader).list(s.cid, s.account.label)


@tool("read", "Темы форума")
async def list_topics(s, chat: Peer, limit: Limit = 30):
    req = getattr(F.messages, "GetForumTopicsRequest", None)
    if req:
        page = await s.client(
            req(peer=s.peer, offset_date=None, offset_id=0, offset_topic=0, limit=limit)
        )
    else:
        page = await s.client(
            F.channels.GetForumTopicsRequest(
                channel=s.peer,
                offset_date=None,
                offset_id=0,
                offset_topic=0,
                limit=limit,
            )
        )
    return {
        "topics": [
            {"id": x.id, "title": x.title}
            for x in page.topics
            if isinstance(x, T.ForumTopic)
        ]
    }


@tool("read", "Контакты без номеров телефонов")
async def list_contacts(s, limit: Limit = 30):
    page = await s.client(F.contacts.GetContactsRequest(hash=0))
    return {
        "contacts": [public(u) for u in page.users[:limit] if isinstance(u, T.User)]
    }


@tool("read", "Участники чата")
async def list_chat_members(s, chat: Peer, limit: Limit = 30):
    """Single bounded view of visible participants in an existing group. No phone numbers."""
    if s.chat >= 0:
        raise ToolDenied("GROUP_REQUIRED")
    return {
        "members": [
            public(u)
            async for u in s.client.iter_participants(s.peer, limit=limit)
            if isinstance(u, T.User) and not u.deleted
        ]
    }


def rich_text(entities):
    return any(
        not isinstance(
            e,
            (
                T.MessageEntityUrl,
                T.MessageEntityEmail,
                T.MessageEntityMention,
                T.MessageEntityHashtag,
                T.MessageEntityBotCommand,
                T.MessageEntityPhone,
                T.MessageEntityCashtag,
            ),
        )
        for e in entities or []
    )


def view(msg):
    result = message_view(msg)
    result["pinned"] = bool(msg.pinned)
    sender = getattr(msg, "sender", None)
    if (
        isinstance(sender, T.User)
        and not sender.deleted
        and not sender.min
        and sender.id == msg.sender_id
    ):
        result["author"] = public(sender)
        if sender.username:
            result["author"]["profile"] = f"https://t.me/{sender.username}"
    if getattr(msg, "poll", None):
        result["options"] = [x.text.text for x in msg.poll.poll.answers]
    return result


async def page(s, limit, **options):
    return [
        view(m)
        async for m in s.client.iter_messages(s.peer, limit=limit, **options)
        if m.chat_id == s.chat and not m.action
    ]


@tool("read", "История сообщений")
async def get_messages(
    s, chat: Peer, limit: Limit = 30, before_id: Mid | None = None, after_id: Cursor = 0
):
    return {
        "messages": await page(
            s, limit, offset_id=before_id or 0, min_id=after_id, reverse=bool(after_id)
        )
    }


@tool("read", "Сообщение по ID")
async def get_message(s, chat: Peer, message_id: Mid):
    return {"message": view(await s.exact(message_id))}


@tool("read", "Ветка обсуждения")
async def get_thread(s, chat: Peer, message_id: Mid, limit: Limit = 30):
    root = await s.exact(message_id)
    return {"root": view(root), "messages": await page(s, limit, reply_to=message_id)}


@tool("read", "Закреплённые сообщения")
async def get_pinned_messages(s, chat: Peer, limit: Limit = 30):
    return {"messages": await page(s, limit, filter=T.InputMessagesFilterPinned())}


@tool("read", "Ссылка на сообщение")
async def get_message_link(s, chat: Peer, message_id: Mid):
    await s.exact(message_id)
    if not isinstance(s.peer, T.InputPeerChannel):
        raise ToolDenied("CHANNEL_OR_SUPERGROUP_REQUIRED")
    link = await s.client(
        F.channels.ExportMessageLinkRequest(channel=s.peer, id=message_id)
    )
    return {"link": link.link}


@tool("read", "Запланированные сообщения")
async def list_scheduled_messages(s, chat: Peer, limit: Limit = 30):
    messages = await s.client.get_messages(s.peer, scheduled=True, limit=limit)
    return {
        "messages": [
            view(m) for m in messages[:limit] if m.chat_id == s.chat and not m.action
        ]
    }


@tool("manage", "Сохранить вложение из Telegram на этом компьютере")
async def save_media(s, chat: Peer, message_id: Mid):
    """Save an approved photo, voice, video, audio, document or spreadsheet up to 200 MiB to the account downloads folder."""
    from .transfers import save

    return await save(s, chat, message_id)


@tool("read", "Медиа сообщения")
async def download_media(s, chat: Peer, message_id: Mid):
    """Return a bounded sanitized photo preview as base64. No filesystem path or arbitrary downloads."""
    data = await s.reader.telegram.message_photo(s.account, chat, message_id, s.guard)
    return {"jpeg_base64": base64.b64encode(data).decode("ascii")}


async def updates(s, cursor, limit, timeout):
    end = asyncio.get_running_loop().time() + timeout
    while True:
        s.guard()
        incoming = []
        async for message in s.client.iter_messages(
            s.peer, limit=limit, min_id=cursor, reverse=True
        ):
            if message.chat_id != s.chat or message.id <= cursor:
                continue
            cursor = message.id
            if not message.action and message.out is False:
                incoming.append(view(message))
        if incoming or asyncio.get_running_loop().time() >= end:
            return {
                "messages": incoming,
                "next_cursor": cursor,
                "timed_out": not incoming and timeout > 0,
            }
        await asyncio.sleep(min(2, max(0, end - asyncio.get_running_loop().time())))


@tool("read", "Новые сообщения")
async def get_updates(s, chat: Peer, cursor: Cursor, limit: Limit = 30):
    """Incoming messages in one numeric chat after a message ID. Advance with next_cursor."""
    return await updates(s, cursor, limit, 0)


@tool("read", "Ожидание сообщений")
async def wait_for_messages(
    s,
    chat: Peer,
    cursor: Cursor,
    timeout_seconds: Annotated[int, Field(ge=1, le=20, strict=True)] = 15,
    limit: Limit = 30,
):
    """Wait for incoming message history in one chat. No edits/deletes event stream."""
    with s.reader.wait_slot(s.cid, s.aid):
        return await updates(s, cursor, limit, timeout_seconds)


def check_text(text):
    if not text.strip() or len(text.encode("utf-16-le")) > 8192:
        raise ToolDenied("INVALID_TEXT")


@tool("manage", "Изменить своё сообщение")
async def edit_message(s, chat: Peer, message_id: Mid, text: Text, expected_text: Text):
    """Edit one own plain-text message. Pass its exact current text to prevent stale overwrites."""
    check_text(text)

    def validate(msg):
        if msg.raw_text != expected_text:
            raise ToolDenied("MESSAGE_CHANGED")
        if msg.media and not isinstance(msg.media, T.MessageMediaWebPage):
            raise ToolDenied("TEXT_MESSAGE_REQUIRED")
        if msg.reply_markup or rich_text(msg.entities):
            raise ToolDenied("RICH_MESSAGE_UNSUPPORTED")

    original = await s.exact(message_id, own=True)
    validate(original)
    if text == expected_text:
        return {"status": "unchanged", "message_id": message_id}
    await s.approve()
    latest = await s.exact(message_id, own=True)
    validate(latest)
    if (
        type(latest.media) is not type(original.media)
        or latest.pinned != original.pinned
    ):
        raise ToolDenied("MESSAGE_CHANGED")
    s.commit()
    await s.client(
        F.messages.EditMessageRequest(
            peer=s.peer,
            id=message_id,
            message=text,
            no_webpage=not bool(original.media),
        )
    )
    receipt = await s.exact(message_id, own=True)
    if receipt.raw_text != text or receipt.pinned != original.pinned:
        raise ToolDenied("VERIFY_FAILED")
    return {
        "status": "edited",
        "message_id": message_id,
        "pinned": bool(receipt.pinned),
    }


async def pin(s, mid, want, notify=False):
    m = await s.exact(mid)
    if bool(m.pinned) == want:
        return {"status": "unchanged", "message_id": mid}
    await s.approve({"message": m.raw_text or ""})
    latest = await s.exact(mid)
    if latest.raw_text != m.raw_text or bool(latest.pinned) == want:
        raise ToolDenied("MESSAGE_CHANGED")
    s.commit()
    await s.client(
        F.messages.UpdatePinnedMessageRequest(
            peer=s.peer, id=mid, silent=not notify, unpin=not want
        )
    )
    if bool((await s.exact(mid)).pinned) != want:
        raise ToolDenied("VERIFY_FAILED")
    return {"status": "pinned" if want else "unpinned", "message_id": mid}


@tool("manage", "Закрепить сообщение")
async def pin_message(s, chat: Peer, message_id: Mid, notify: StrictBool = False):
    """Pin one message, silently by default. Keep all existing pins."""
    return await pin(s, message_id, True, notify)


@tool("manage", "Открепить одно сообщение")
async def unpin_message(s, chat: Peer, message_id: Mid):
    return await pin(s, message_id, False)


async def draft(s):
    result = await s.client(
        F.messages.GetPeerDialogsRequest(peers=[T.InputDialogPeer(s.peer)])
    )
    if len(result.dialogs) != 1 or utils.get_peer_id(result.dialogs[0].peer) != s.chat:
        raise ToolDenied("DIALOG_NOT_FOUND")
    d = result.dialogs[0].draft
    if not d or isinstance(d, T.DraftMessageEmpty):
        return ""
    if (
        not isinstance(d, T.DraftMessage)
        or d.reply_to
        or d.media
        or rich_text(d.entities)
        or getattr(d, "effect", None)
        or getattr(d, "suggested_post", None)
        or getattr(d, "rich_message", None)
    ):
        raise ToolDenied("COMPLEX_DRAFT_EXISTS")
    return d.message


@tool("read", "Читать черновик")
async def get_draft(s, chat: Peer):
    return {"text": await draft(s)}


@tool("manage", "Сохранить черновик без отправки")
async def save_draft(
    s,
    chat: Peer,
    text: Text,
    expected_text: Annotated[str, Field(max_length=4096)] = "",
):
    """Save a plain Telegram cloud draft. Only an empty draft can be filled unless expected_text matches."""
    check_text(text)
    if await draft(s) != expected_text:
        raise ToolDenied("DRAFT_CHANGED")
    if text == expected_text:
        return {"status": "unchanged"}
    await s.approve()
    if await draft(s) != expected_text:
        raise ToolDenied("DRAFT_CHANGED")
    s.commit()
    if (
        not await s.client(
            F.messages.SaveDraftRequest(peer=s.peer, message=text, no_webpage=True)
        )
        or await draft(s) != text
    ):
        raise ToolDenied("VERIFY_FAILED")
    return {"status": "draft_saved"}


@tool("manage", "Отметить прочитанным до сообщения")
async def mark_read(s, chat: Peer, max_id: Mid):
    await s.exact(max_id)
    req = (
        F.channels.ReadHistoryRequest(channel=s.peer, max_id=max_id)
        if isinstance(s.peer, T.InputPeerChannel)
        else F.messages.ReadHistoryRequest(peer=s.peer, max_id=max_id)
    )
    return await s.apply(req, "read")


def unique(ids):
    if len(set(ids)) != len(ids):
        raise ToolDenied("DUPLICATE_ID")


@tool("delete", "Удалить сообщения")
async def delete_messages(
    s, chat: Peer, message_ids: Ids, for_everyone: StrictBool = False
):
    """Delete only the listed IDs after checking each belongs to this chat. Channels require for_everyone."""
    unique(message_ids)
    channel = isinstance(s.peer, T.InputPeerChannel)
    if channel and not for_everyone:
        raise ToolDenied("CHANNEL_REQUIRES_FOR_EVERYONE")
    previews = [(await s.exact(i)).raw_text or "" for i in message_ids]
    await s.approve(previews)
    if previews != [(await s.exact(i)).raw_text or "" for i in message_ids]:
        raise ToolDenied("MESSAGE_CHANGED")
    req = (
        F.channels.DeleteMessagesRequest(channel=s.peer, id=message_ids)
        if channel
        else F.messages.DeleteMessagesRequest(id=message_ids, revoke=for_everyone)
    )
    s.commit()
    await s.client(req)
    return {"status": "delete_requested", "message_ids": message_ids}


@tool("delete", "Удалить запланированные сообщения")
async def delete_scheduled_messages(s, chat: Peer, message_ids: Ids):
    unique(message_ids)

    async def current():
        rows = await s.client(
            F.messages.GetScheduledMessagesRequest(peer=s.peer, id=message_ids)
        )
        messages = {
            m.id: m
            for m in rows.messages
            if getattr(m, "peer_id", None) and utils.get_peer_id(m.peer_id) == s.chat
        }
        if set(messages) != set(message_ids) or len(rows.messages) != len(message_ids):
            raise ToolDenied("SCHEDULED_MESSAGE_NOT_FOUND")
        return [
            (
                i,
                str(messages[i].date),
                messages[i].message,
                media_key(messages[i]),
                str(messages[i].edit_date),
            )
            for i in message_ids
        ]

    before = await current()
    await s.approve(before)
    if await current() != before:
        raise ToolDenied("SCHEDULE_CHANGED")
    s.commit()
    await s.client(
        F.messages.DeleteScheduledMessagesRequest(peer=s.peer, id=message_ids)
    )
    return {"status": "delete_requested", "message_ids": message_ids}


def media_key(message):
    media = message.media
    return (
        type(media).__name__,
        *[
            getattr(getattr(media, key, None), "id", None)
            for key in ("photo", "document", "poll", "webpage")
        ],
    )


@tool("send", "Переслать сообщения")
async def forward_messages(
    s,
    from_chat: Peer,
    to_chat: Peer,
    message_ids: Ids,
    silent: StrictBool = True,
    schedule_at: Schedule | None = None,
):
    """Forward up to 20 messages from an allowed source to one allowed destination."""
    unique(message_ids)
    from .write import _chat_id

    source = _chat_id(from_chat, s.account)
    if source == s.chat:
        raise ToolDenied("DISTINCT_CHATS_REQUIRED")

    def check_source():
        with s.store.transaction() as db:
            if not db.execute(
                "SELECT 1 FROM chat_allowlist WHERE client_id=? AND account_id=? AND chat_id=?",
                (s.cid, s.aid, source),
            ).fetchone():
                hub = getattr(s.store, "live_hub", None)
                if not hub or not hub.permits(db, s.cid, s.aid, source):
                    raise ToolDenied("SOURCE_CHAT_NOT_ALLOWED")

    check_source()
    label, (_, peer) = await s.reader.telegram.prepare_write(s.account, source)

    async def inspect_source():
        values = []
        for mid in message_ids:
            m = await s.exact(mid, peer=peer, chat=source)
            if getattr(m, "noforwards", False):
                raise ToolDenied("PROTECTED_CONTENT")
            values.append(
                (
                    m.raw_text or "",
                    media_key(m),
                    str(getattr(m, "edit_date", None)),
                )
            )
        return values

    previews = await inspect_source()
    await s.approve({"from": label, "messages": previews, **warning(schedule_at)})
    if await inspect_source() != previews:
        raise ToolDenied("SOURCE_CHANGED")
    check_source()
    when = delivery(schedule_at)
    s.commit()
    result = await s.client(
        F.messages.ForwardMessagesRequest(
            from_peer=peer,
            to_peer=s.peer,
            id=message_ids,
            silent=silent,
            schedule_date=when,
        )
    )
    if when:
        return receipt(result, s.chat, when, len(message_ids))
    return {"status": "forward_requested", "count": len(message_ids)}


async def person(s, value):
    if not value.isdecimal() or int(value) == s.aid or not 0 < int(value) < 2**63:
        raise ToolDenied("OTHER_USER_ID_REQUIRED")
    target = await s.reader.telegram._target(s.client, int(value))
    if not isinstance(target, T.InputPeerUser) or target.user_id != int(value):
        raise ToolDenied("USER_MISMATCH")
    return target


def require_person(s):
    if not isinstance(s.peer, T.InputPeerUser) or s.chat == s.aid:
        raise ToolDenied("OTHER_USER_ID_REQUIRED")
    return utils.get_input_user(s.peer)


@tool("manage", "Сохранить контакт без передачи номера владельца")
async def add_contact(
    s,
    user: Peer,
    first_name: Short,
    last_name: Annotated[str, Field(max_length=128)] = "",
):
    return await s.apply(
        F.contacts.AddContactRequest(
            id=require_person(s),
            first_name=first_name,
            last_name=last_name,
            phone="",
            add_phone_privacy_exception=False,
        ),
        "saved",
    )


@tool("delete", "Удалить контакт")
async def delete_contact(s, user: Peer):
    return await s.apply(
        F.contacts.DeleteContactsRequest(id=[require_person(s)]), "deleted"
    )


@tool("delete", "Заблокировать пользователя")
async def block_user(s, user: Peer):
    require_person(s)
    return await s.apply(F.contacts.BlockRequest(id=s.peer), "blocked")


@tool("manage", "Разблокировать пользователя")
async def unblock_user(s, user: Peer):
    require_person(s)
    return await s.apply(F.contacts.UnblockRequest(id=s.peer), "unblocked")


@tool("manage", "Изменить свой профиль")
async def update_profile(
    s,
    first_name: Short | None = None,
    last_name: Annotated[str, Field(max_length=64)] | None = None,
    bio: Annotated[str, Field(max_length=70)] | None = None,
):
    """Update only supplied profile fields. Requires the account's own allowed ID."""
    if first_name is last_name is bio is None:
        raise ToolDenied("EMPTY_CHANGE")
    return await s.apply(
        F.account.UpdateProfileRequest(
            first_name=first_name, last_name=last_name, about=bio
        ),
        "updated",
    )


async def notify(s, mute):
    settings = T.InputPeerNotifySettings(mute_until=2147483647 if mute else 0)
    return await s.apply(
        F.account.UpdateNotifySettingsRequest(
            peer=T.InputNotifyPeer(s.peer), settings=settings
        ),
        "muted" if mute else "unmuted",
    )


@tool("manage", "Выключить уведомления")
async def mute_chat(s, chat: Peer):
    return await notify(s, True)


@tool("manage", "Включить уведомления")
async def unmute_chat(s, chat: Peer):
    return await notify(s, False)


async def archive(s, enabled):
    return await s.apply(
        F.folders.EditPeerFoldersRequest(
            folder_peers=[T.InputFolderPeer(s.peer, int(enabled))]
        ),
        "archived" if enabled else "unarchived",
    )


@tool("manage", "В архив")
async def archive_chat(s, chat: Peer):
    return await archive(s, True)


@tool("manage", "Из архива")
async def unarchive_chat(s, chat: Peer):
    return await archive(s, False)


@tool("manage", "Вступить в канал или супергруппу")
async def join_chat(s, chat: Peer):
    """Join a known numeric channel or supergroup. Invite URLs are not accepted."""
    if not isinstance(s.peer, T.InputPeerChannel):
        raise ToolDenied("CHANNEL_REQUIRED")
    return await s.apply(F.channels.JoinChannelRequest(channel=s.peer), "joined")


@tool("manage", "Создать группу или канал")
async def create_group(
    s,
    title: Short,
    type: Literal["supergroup", "channel"] = "supergroup",
    description: Annotated[str, Field(max_length=255)] = "",
):
    """Create an empty supergroup or channel. Inviting members is a separate action."""
    req = F.channels.CreateChannelRequest(
        title=title,
        about=description,
        broadcast=type == "channel",
        megagroup=type == "supergroup",
    )
    await s.approve()
    s.commit()
    result = await s.client(req)
    return {"status": "created", "chats": [public(c) for c in result.chats]}


@tool("manage", "Изменить название или описание чата")
async def edit_chat(
    s,
    chat: Peer,
    title: Short | None = None,
    description: Annotated[str, Field(max_length=255)] | None = None,
):
    if (title is None) == (description is None) or s.chat >= 0:
        raise ToolDenied("ONE_GROUP_FIELD_REQUIRED")
    if description is not None:
        req = F.messages.EditChatAboutRequest(peer=s.peer, about=description)
    elif isinstance(s.peer, T.InputPeerChannel):
        req = F.channels.EditTitleRequest(channel=s.peer, title=title)
    else:
        req = F.messages.EditChatTitleRequest(chat_id=s.peer.chat_id, title=title)
    return await s.apply(req, "updated")


@tool("delete", "Выйти из группы или канала")
async def leave_chat(s, chat: Peer):
    if isinstance(s.peer, T.InputPeerChannel):
        req = F.channels.LeaveChannelRequest(channel=s.peer)
    elif isinstance(s.peer, T.InputPeerChat):
        req = F.messages.DeleteChatUserRequest(
            chat_id=s.peer.chat_id, user_id=T.InputUserSelf(), revoke_history=False
        )
    else:
        raise ToolDenied("GROUP_REQUIRED")
    return await s.apply(req, "left")


async def clear(s, max_id, keep):
    if not isinstance(s.peer, T.InputPeerUser) or s.chat == s.aid:
        raise ToolDenied("PRIVATE_CONTACT_REQUIRED")
    await s.exact(max_id)
    await s.approve()
    latest = await s.client.get_messages(s.peer, limit=1)
    if not latest or latest[0].id != max_id or latest[0].chat_id != s.chat:
        raise ToolDenied("HISTORY_CHANGED")
    s.commit()
    receipt = await s.client(
        F.messages.DeleteHistoryRequest(
            peer=s.peer, max_id=max_id, just_clear=keep, revoke=False
        )
    )
    return {"status": "partial" if receipt.offset else "cleared", "for_everyone": False}


@tool("delete", "Очистить личную историю только у себя")
async def delete_chat_history(s, chat: Peer, max_id: Mid):
    """Only on your side of a private chat, through the exact last message ID."""
    return await clear(s, max_id, True)


@tool("delete", "Удалить личный диалог только у себя")
async def delete_chat(s, chat: Peer, max_id: Mid):
    """Remove a private dialog only on your side. Never destroys a group or channel."""
    return await clear(s, max_id, False)


@tool("manage", "Пригласить участников группы")
async def add_chat_members(
    s, chat: Peer, users: Annotated[list[Peer], Field(min_length=1, max_length=10)]
):
    unique(users)
    people = [utils.get_input_user(await person(s, v)) for v in users]
    if isinstance(s.peer, T.InputPeerChannel):
        req = F.channels.InviteToChannelRequest(channel=s.peer, users=people)
    elif isinstance(s.peer, T.InputPeerChat) and len(people) == 1:
        req = F.messages.AddChatUserRequest(
            chat_id=s.peer.chat_id, user_id=people[0], fwd_limit=0
        )
    else:
        raise ToolDenied("GROUP_OR_SINGLE_USER_REQUIRED")
    await s.approve()
    s.commit()
    response = await s.client(req)
    missing = [str(m.user_id) for m in getattr(response, "missing_invitees", [])]
    return {
        "status": "partial" if missing else "invite_requested",
        "not_added": missing,
    }


async def ban(s, user, active):
    if not isinstance(s.peer, T.InputPeerChannel):
        raise ToolDenied("SUPERGROUP_REQUIRED")
    member = await person(s, user)
    req = F.channels.EditBannedRequest(
        channel=s.peer,
        participant=member,
        banned_rights=T.ChatBannedRights(until_date=None, view_messages=active),
    )
    return await s.apply(req, "banned" if active else "unbanned")


@tool("delete", "Заблокировать участника группы")
async def ban_chat_member(s, chat: Peer, user: Peer):
    return await ban(s, user, True)


@tool("manage", "Снять ограничения с участника")
async def unban_chat_member(s, chat: Peer, user: Peer):
    return await ban(s, user, False)


@tool("delete", "Исключить участника из группы")
async def kick_chat_member(s, chat: Peer, user: Peer):
    member = await person(s, user)
    if isinstance(s.peer, T.InputPeerChat):
        return await s.apply(
            F.messages.DeleteChatUserRequest(
                chat_id=s.peer.chat_id,
                user_id=utils.get_input_user(member),
                revoke_history=False,
            ),
            "removed",
        )
    if not isinstance(s.peer, T.InputPeerChannel):
        raise ToolDenied("SUPERGROUP_REQUIRED")
    info = await s.client(
        F.channels.GetParticipantRequest(channel=s.peer, participant=member)
    )
    if not isinstance(info.participant, T.ChannelParticipant):
        raise ToolDenied("ORDINARY_MEMBER_REQUIRED")
    await s.approve()
    s.commit()
    await s.client(
        F.channels.EditBannedRequest(
            channel=s.peer,
            participant=member,
            banned_rights=T.ChatBannedRights(
                until_date=timedelta(seconds=90), view_messages=True
            ),
        )
    )
    s.guard(approved=True)
    await s.client(
        F.channels.EditBannedRequest(
            channel=s.peer,
            participant=member,
            banned_rights=T.ChatBannedRights(until_date=None, view_messages=False),
        )
    )
    return {"status": "removed"}


@tool("send", "Отправить подготовленный файл")
async def send_file(
    s,
    chat: Peer,
    filename: Short,
    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
    caption: Annotated[str, Field(max_length=1024)] = "",
    schedule_at: Schedule | None = None,
    voice_seconds: Annotated[int, Field(ge=1, le=7200, strict=True)] | None = None,
    silent: StrictBool = False,
):
    """Only a file staged by the owner in post-outbox. No arbitrary paths, URLs or dynamic reads."""
    from .saved_posts import MIME_TYPES, read_attachment
    from .transfers import FORMATS

    if len(caption.encode("utf-16-le")) > 2048:
        raise ToolDenied("CAPTION_TOO_LONG")
    asset = await asyncio.to_thread(
        read_attachment,
        s.store.path.parent / "post-outbox",
        {"filename": filename, "sha256": sha256},
        formats={**FORMATS, **MIME_TYPES},
    )
    if voice_seconds is not None and (
        asset.mime_type != "audio/ogg"
        or not asset.data.startswith(b"OggS")
        or b"OpusHead" not in asset.data[:256]
    ):
        raise ToolDenied("OGG_OPUS_REQUIRED")
    await s.approve(
        {
            "bytes": len(asset.data),
            "content_type": asset.mime_type,
            **warning(schedule_at),
        }
    )
    delivery(schedule_at)
    s.commit()
    uploaded = await s.client.upload_file(
        asset.data,
        file_name=asset.filename,
        progress_callback=lambda *_: s.guard(approved=True),
    )
    s.guard(approved=True)
    if asset.mime_type in {"image/jpeg", "image/png"}:
        media = T.InputMediaUploadedPhoto(file=uploaded)
    else:
        attrs = [T.DocumentAttributeFilename(asset.filename)]
        if voice_seconds is not None:
            attrs.append(T.DocumentAttributeAudio(duration=voice_seconds, voice=True))
        media = T.InputMediaUploadedDocument(
            file=uploaded,
            mime_type=asset.mime_type,
            attributes=attrs,
        )
    when = delivery(schedule_at)
    result = await s.client(
        F.messages.SendMediaRequest(
            peer=s.peer, media=media, message=caption, silent=silent, schedule_date=when
        )
    )
    if when:
        return receipt(result, s.chat, when, 1)
    return {"status": "sent", "filename": asset.filename}


@tool("send", "Создать опрос")
async def send_poll(
    s,
    chat: Peer,
    question: Annotated[str, Field(min_length=1, max_length=255)],
    options: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=100)]],
        Field(min_length=2, max_length=10),
    ],
    multiple_choice: StrictBool = False,
    public_voters: StrictBool = False,
    silent: StrictBool = False,
):
    unique(options)
    if not question.strip() or any(not item.strip() for item in options):
        raise ToolDenied("EMPTY_POLL_TEXT")
    answers = [
        T.PollAnswer(text=T.TextWithEntities(item, []), option=bytes([i]))
        for i, item in enumerate(options)
    ]
    poll = T.Poll(
        id=0,
        question=T.TextWithEntities(question, []),
        answers=answers,
        hash=0,
        multiple_choice=multiple_choice,
        public_voters=public_voters,
    )
    return await s.apply(
        F.messages.SendMediaRequest(
            peer=s.peer, media=T.InputMediaPoll(poll), message="", silent=silent
        ),
        "sent",
    )


@tool("send", "Проголосовать в опросе")
async def vote_poll(
    s,
    chat: Peer,
    message_id: Mid,
    options: Annotated[list[Cursor], Field(min_length=1, max_length=10)],
):
    """Vote using zero-based answer numbers. Public votes are identified in the approval."""
    unique(options)
    msg = await s.exact(message_id)
    if not isinstance(msg.media, T.MessageMediaPoll):
        raise ToolDenied("POLL_REQUIRED")
    poll = msg.media.poll
    if (
        poll.closed
        or max(options) >= len(poll.answers)
        or (not poll.multiple_choice and len(options) > 1)
    ):
        raise ToolDenied("INVALID_POLL_OPTION")
    await s.approve(
        {
            "public": bool(poll.public_voters),
            "question": poll.question.text,
            "answers": [poll.answers[i].text.text for i in options],
        }
    )
    current = await s.exact(message_id)
    if current.media.poll != poll:
        raise ToolDenied("POLL_CHANGED")
    s.commit()
    await s.client(
        F.messages.SendVoteRequest(
            peer=s.peer,
            msg_id=message_id,
            options=[poll.answers[i].option for i in options],
        )
    )
    return {"status": "voted"}


@tool("send", "Нажать кнопку Telegram-бота")
async def click_button(
    s, chat: Peer, message_id: Mid, row: Cursor, column: Cursor, expected_text: Short
):
    """Zero-based coordinates. Only text-matched callback buttons, no URLs, payments or credentials."""

    def button(msg):
        if not isinstance(msg.reply_markup, T.ReplyInlineMarkup):
            raise ToolDenied("INLINE_BUTTON_REQUIRED")
        try:
            b = msg.reply_markup.rows[row].buttons[column]
        except IndexError:
            raise ToolDenied("INVALID_BUTTON") from None
        if (
            not isinstance(b, T.KeyboardButtonCallback)
            or b.text != expected_text
            or b.requires_password
        ):
            raise ToolDenied("UNSUPPORTED_BUTTON")
        return b

    m = await s.exact(message_id)
    b = button(m)
    await s.approve({"message": m.raw_text})
    current = await s.exact(message_id)
    if button(current) != b or current.raw_text != m.raw_text:
        raise ToolDenied("BUTTON_CHANGED")
    s.commit()
    answer = await s.client(
        F.messages.GetBotCallbackAnswerRequest(
            peer=s.peer, msg_id=message_id, data=b.data
        )
    )
    return {"status": "clicked", "message": answer.message or ""}


EventCursor = Annotated[str, Field(pattern=r"^[a-f0-9]{24}:[0-9]{1,18}$")]


@tool("read", "События всех чатов аккаунта")
async def get_events(s, cursor: EventCursor | None = None, limit: Limit = 30):
    """Account-wide Telegram changes. Use next_cursor, recover recovery_chats via get_updates from each last seen ID. If unknown_gap check all tracked chats. No message bodies."""
    hub = getattr(s.store, "live_hub", None)
    if not hub:
        raise ToolDenied("LIVE_NOT_ENABLED")
    return await hub.events(s, cursor, limit, 0)


@tool("read", "Ждать события во всех чатах аккаунта")
async def wait_for_events(
    s,
    cursor: EventCursor | None = None,
    limit: Limit = 30,
    timeout_seconds: Annotated[int, Field(ge=1, le=25, strict=True)] = 20,
):
    """Wait for new, edited, deleted or reaction events for the account. A deletion can have unknown chat_id."""
    hub = getattr(s.store, "live_hub", None)
    if not hub:
        raise ToolDenied("LIVE_NOT_ENABLED")
    with s.reader.wait_slot(s.cid, s.aid):
        return await hub.events(s, cursor, limit, timeout_seconds)


@tool("send", "Запланировать сообщение в Telegram")
async def schedule_message(
    s,
    chat: Peer,
    text: Text,
    schedule_at: Schedule,
    reply_to: Mid | None = None,
    silent: StrictBool = False,
):
    """Native Telegram queue. RFC 3339 with explicit zone, 1 minute to 365 days. STOP does not cancel queued items."""
    check_text(text)
    info = warning(schedule_at)
    if reply_to is not None:
        await s.exact(reply_to)
    await s.approve(info)
    when = delivery(schedule_at)
    request = F.messages.SendMessageRequest(
        peer=s.peer,
        message=text,
        no_webpage=True,
        silent=silent,
        reply_to=T.InputReplyToMessage(reply_to) if reply_to else None,
        schedule_date=when,
    )
    s.commit()
    return receipt(await s.client(request), s.chat, when, 1)


@tool("manage", "Снять ВСЕ закрепы в чате без удаления сообщений", full=True)
async def unpin_all_messages(s, chat: Peer):
    """Unpin all messages in one chat after approval. Requires full access. No messages are deleted."""

    async def snapshot():
        pins = await s.client.get_messages(
            s.peer, limit=501, filter=T.InputMessagesFilterPinned()
        )
        if len(pins) > 500 or (getattr(pins, "total", None) or 0) > len(pins):
            raise ToolDenied("PIN_LIST_INCOMPLETE")
        if any(m.chat_id != s.chat for m in pins):
            raise ToolDenied("TELEGRAM_CHAT_MISMATCH")
        return sorted(m.id for m in pins)

    ids = await snapshot()
    if not ids:
        return {"status": "unchanged", "count": 0}
    await s.approve({"count": len(ids), "pinned_message_ids": ids})
    if ids != await snapshot():
        raise ToolDenied("PIN_LIST_CHANGED")
    s.commit()
    result = await s.client(F.messages.UnpinAllMessagesRequest(peer=s.peer))
    if result.offset or await snapshot():
        raise ToolDenied("VERIFY_FAILED")
    return {"status": "unpinned", "count": len(ids)}


@tool("send", "Отправить файл по публичной ссылке HTTPS через Telegram")
async def send_file_url(
    s,
    chat: Peer,
    url: Annotated[str, Field(min_length=12, max_length=1024)],
    kind: Literal["photo", "document"] = "document",
    caption: Annotated[str, Field(max_length=1024)] = "",
    silent: StrictBool = False,
    schedule_at: Schedule | None = None,
):
    """Telegram fetches the public HTTPS link. Use a DNS hostname without credentials, query, fragment or port. Contents can change."""
    import re

    # Deliberately never resolve or fetch on the owner's machine.
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]{3,253})/([a-zA-Z0-9._~/%+-]+)", url)
    if not match or re.search(r"%(?![a-fA-F0-9]{2})|%(?:0.|1.|7f|5c)", url, re.IGNORECASE):
        raise ToolDenied("PUBLIC_HTTPS_URL_REQUIRED")
    host = match[1].lower()
    labels = host.split(".")
    if (
        len(labels) < 2
        or not re.fullmatch("[a-z]{2,63}", labels[-1])
        or labels[-1]
        in {
            "localhost",
            "test",
            "local",
            "internal",
            "invalid",
            "onion",
            "lan",
            "home",
            "arpa",
        }
        or any(
            not re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        )
    ):
        raise ToolDenied("PUBLIC_HTTPS_URL_REQUIRED")
    if len(caption.encode("utf-16-le")) > 2048:
        raise ToolDenied("CAPTION_TOO_LONG")
    await s.approve(
        {
            "warning": "Telegram получит ссылку. Содержимое файла по ссылке может измениться.",
            **warning(schedule_at),
        }
    )
    media = (
        T.InputMediaPhotoExternal(url)
        if kind == "photo"
        else T.InputMediaDocumentExternal(url)
    )
    when = delivery(schedule_at)
    s.commit()
    result = await s.client(
        F.messages.SendMediaRequest(
            peer=s.peer, media=media, message=caption, silent=silent, schedule_date=when
        )
    )
    if when:
        return receipt(result, s.chat, when, 1)
    return {"status": "sent", "kind": kind}
