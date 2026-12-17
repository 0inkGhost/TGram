"""Verified Telegram attachments. The destination never comes from an MCP caller or a Telegram filename."""

import hashlib
import os
import secrets
import stat
import tempfile

from telethon import types as T

from .media import is_protected
from .read import ToolDenied
from .saved_posts import _reparse

MAX_BYTES = 200 * 1024 * 1024
QUOTA = 5 * 1024**3
FORMATS = {
    "pdf": "application/pdf",
    "csv": "text/csv",
    "txt": "text/plain",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "mov": "video/quicktime",
    "webm": "video/webm",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
}
SUPPORTED = {
    v: k
    for k, v in {
        **FORMATS,
        "mp4": "video/mp4",
        "jpg": "image/jpeg",
        "png": "image/png",
    }.items()
}
SUPPORTED.update(
    {"application/ogg": "ogg", "audio/x-wav": "wav", "application/csv": "csv"}
)


def private_folder(parent, aid, size):
    folder = parent
    for name in ("downloads", str(aid)):
        folder = folder / name
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or _reparse(info)
            or folder.resolve() != folder.absolute()
        ):
            raise ToolDenied("MEDIA_DIRECTORY_UNSAFE")
    if size + sum(p.lstat().st_size for p in folder.iterdir()) > QUOTA:
        raise ToolDenied("MEDIA_QUOTA_EXCEEDED")
    return folder


def describe(entity, message):
    media = message.media
    if is_protected(message, entity) or getattr(message, "ttl_period", None):
        raise ToolDenied("MEDIA_PROTECTED")
    if isinstance(media, T.MessageMediaPhoto) and isinstance(media.photo, T.Photo):
        doc = media.photo
        sizes = [
            p for p in doc.sizes if isinstance(p, (T.PhotoSize, T.PhotoSizeProgressive))
        ]
        if not sizes:
            raise ToolDenied("MEDIA_SIZE_INVALID")
        variant = max(sizes, key=lambda x: x.w * x.h)
        size = variant.size if isinstance(variant, T.PhotoSize) else max(variant.sizes)
        location = T.InputPhotoFileLocation(
            id=doc.id,
            access_hash=doc.access_hash,
            file_reference=doc.file_reference,
            thumb_size=variant.type,
        )
        mime = "image/jpeg"
    elif isinstance(media, T.MessageMediaDocument) and isinstance(
        media.document, T.Document
    ):
        doc = media.document
        location = doc
        size = doc.size
        mime = doc.mime_type.lower()
        if mime not in SUPPORTED:
            raise ToolDenied("MEDIA_FORMAT_UNSUPPORTED")
    else:
        raise ToolDenied("MEDIA_REQUIRED")
    if type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ToolDenied("MEDIA_SIZE_INVALID")
    return location, (doc.id, doc.dc_id, size, mime)


async def save(s, chat, mid):
    async def exact():
        client, peer, entity, msg = await s.reader.telegram._exact_media_message(
            s.account, chat, mid, s.guard
        )
        if client is not s.client or peer != s.chat:
            raise ToolDenied("MEDIA_PEER_MISMATCH")
        return describe(entity, msg)

    _, identity = await exact()
    doc_id, dc, size, mime = identity
    await s.approve(
        {
            "bytes": size,
            "type": mime,
            "media_id": str(doc_id),
            "destination": f"downloads/{s.aid}",
        }
    )
    if s.reader.download_slot.locked():
        raise ToolDenied("MEDIA_BUSY")
    async with s.reader.download_slot:
        location, latest = await exact()
        if latest != identity:
            raise ToolDenied("MEDIA_CHANGED")
        s.commit()
        root = s.store.path.parent
        folder = private_folder(root, s.aid, size)
        digest = hashlib.sha256()
        count = 0
        with tempfile.NamedTemporaryFile(dir=folder, delete_on_close=False) as temp:
            stream = s.client.iter_download(
                location, file_size=size, dc_id=dc, request_size=512 * 1024
            )
            try:
                async for chunk in stream:
                    s.guard(approved=True)
                    count += len(chunk)
                    if count > size:
                        raise ToolDenied("MEDIA_SIZE_MISMATCH")
                    digest.update(chunk)
                    temp.write(chunk)
            finally:
                if hasattr(stream, "close"):
                    await stream.close()
                elif hasattr(stream, "aclose"):
                    await stream.aclose()
            if count != size:
                raise ToolDenied("MEDIA_SIZE_MISMATCH")
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            s.guard(approved=True)
            folder = private_folder(root, s.aid, 0)
            filename = secrets.token_hex(16) + "." + SUPPORTED[mime] + ".download"
            dest = folder / filename
            os.link(temp.name, dest)
        return {
            "status": "saved",
            "file": dest.relative_to(root).as_posix(),
            "bytes": size,
            "mime_type": mime,
            "sha256": digest.hexdigest(),
        }
