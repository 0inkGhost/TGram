import asyncio

from telethon import events, functions, types

from .media import (
    MAX_PHOTO_BYTES,
    MAX_PHOTO_SIDE,
    BoundedPhotoBuffer,
    is_protected,
    sanitized_preview,
)
from .telegram import create_client

MAX_VOICE_SECONDS = 120


def has_business_photo(message):
    return bool(getattr(message, "photo", None)
                and not getattr(message, "has_protected_content", False)
                and not getattr(message, "has_media_spoiler", False))


async def photo_preview(bot, message, eligible):
    if not has_business_photo(message) or not eligible():
        return None
    candidates = [
        item for item in message.photo
        if type(item.file_size) is int and 0 < item.file_size <= MAX_PHOTO_BYTES
        and 0 < item.width <= MAX_PHOTO_SIDE and 0 < item.height <= MAX_PHOTO_SIDE
    ]
    if not candidates:
        return None
    selected = max(candidates, key=lambda item: item.width * item.height)

    def check_permission():
        if not eligible():
            raise RuntimeError("BUSINESS_MEDIA_INACTIVE")

    with BoundedPhotoBuffer(MAX_PHOTO_BYTES, check_permission) as destination:
        async with asyncio.timeout(12):
            await bot.download(selected.file_id, destination=destination, timeout=10)
        check_permission()
        return sanitized_preview(destination.getvalue())


class TelegramVoiceTranscriber:
    def __init__(self, cipher):
        self.cipher = cipher

    async def __call__(self, owner_id, peer_id, message_id, eligible):
        if not eligible():
            return None
        account = self.cipher.store.account(owner_id)
        if account is None:
            return None
        client = create_client(self.cipher.decrypt(account.session_enc), self.cipher.api_credentials(), login=True)
        try:
            async with asyncio.timeout(25):
                await client.connect()
                me = await client.get_me()
                if me is None or me.bot or me.id != owner_id or not eligible():
                    return None
                message = await client.get_messages(None, ids=message_id)
                if (message is None or message.id != message_id or message.out
                        or not isinstance(message.peer_id, types.PeerUser) or message.peer_id.user_id != peer_id
                        or message.sender_id != peer_id or not message.voice or is_protected(message)):
                    return None
                audio = next((item for item in message.voice.attributes
                              if isinstance(item, types.DocumentAttributeAudio) and item.voice), None)
                if audio is None or not 0 < audio.duration <= MAX_VOICE_SECONDS:
                    return None
                peer = await message.get_input_chat()
                if not isinstance(peer, types.InputPeerUser) or peer.user_id != peer_id or not eligible():
                    return None

                completed = asyncio.get_running_loop().create_future()

                async def receive(update):
                    if (not update.pending and update.msg_id == message_id
                            and isinstance(update.peer, types.PeerUser) and update.peer.user_id == peer_id
                            and not completed.done()):
                        completed.set_result(update)

                client.add_event_handler(receive, events.Raw(types.UpdateTranscribedAudio))
                try:
                    result = await client(functions.messages.TranscribeAudioRequest(peer, message_id))
                    if result.pending:
                        final = await completed
                        if final.transcription_id != result.transcription_id:
                            return None
                        result = final
                    return result.text.strip()[:1200] if eligible() else None
                finally:
                    client.remove_event_handler(receive)
                    completed.cancel()
        finally:
            await client.disconnect()
