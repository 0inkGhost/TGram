"""Bounded photo previews and inert Telegram attachment metadata."""
import re
import warnings
from io import BytesIO

from PIL import Image
from telethon import types

from .read import ToolDenied

MAX_PHOTO_BYTES = 1024 * 1024
MAX_PREVIEW_BYTES = 512 * 1024
MAX_PHOTO_PIXELS = 2048 * 2048
MAX_PHOTO_SIDE = 2048
PREVIEW_SIDE = 1024


def is_protected(message, entity=None):
    media = getattr(message, "media", None)
    return bool(getattr(message, "noforwards", False) or getattr(entity, "noforwards", False)
                or getattr(message, "restriction_reason", None) or getattr(entity, "restricted", False)
                or getattr(media, "spoiler", False) or getattr(media, "ttl_seconds", None) is not None)


def _size_bytes(variant):
    if isinstance(variant, types.PhotoSize):
        value = variant.size
    elif isinstance(variant, types.PhotoSizeProgressive):
        sizes = variant.sizes
        if not sizes or any(type(n) is not int or n <= 0 for n in sizes):
            return None
        value = max(sizes)
    else:
        return None
    return value if type(value) is int and 0 < value < 2**63 else None


def photo_candidate(photo):
    if not isinstance(photo, types.Photo):
        return None
    candidates = []
    variants = photo.sizes + (photo.video_sizes or [])
    for variant in photo.sizes[:32]:
        kind = getattr(variant, "type", None)
        if (not isinstance(kind, str) or not re.fullmatch(r"[A-Za-z0-9]{1,8}", kind)
                or sum(getattr(item, "type", None) == kind for item in variants) != 1):
            continue
        size = _size_bytes(variant)
        if size is None or size > MAX_PHOTO_BYTES:
            continue
        w, h = variant.w, variant.h
        if (type(w) is int and type(h) is int and 0 < w <= MAX_PHOTO_SIDE and 0 < h <= MAX_PHOTO_SIDE
                and w * h <= MAX_PHOTO_PIXELS):
            candidates.append((w * h, size, variant))
    return max(candidates, key=lambda item: item[:2])[1:] if candidates else None


def _display_name(value):
    if not isinstance(value, str):
        return None
    return "".join(c if c.isprintable() else "?" for c in value[:160])


def media_view(message, entity=None):
    media = getattr(message, "media", None)
    if media is None or isinstance(media, types.MessageMediaEmpty):
        return None
    protected = is_protected(message, entity)
    info = {"kind": "other", "protected": protected, "preview_candidate": False}
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        candidate = photo_candidate(media.photo)
        info["kind"] = "photo"
        if candidate is not None:
            size, variant = candidate
            info.update(width=variant.w, height=variant.h, preview_bytes=size, preview_candidate=not protected)
    elif isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        doc = media.document
        info["kind"] = "document"
        for attr in doc.attributes:
            if isinstance(attr, types.DocumentAttributeFilename):
                info["file_name"] = _display_name(attr.file_name)
            elif isinstance(attr, types.DocumentAttributeSticker):
                info["kind"] = "sticker"
            elif isinstance(attr, types.DocumentAttributeAnimated):
                info["kind"] = "animation"
            elif isinstance(attr, types.DocumentAttributeVideo) and info["kind"] == "document":
                info["kind"] = "video"
            elif isinstance(attr, types.DocumentAttributeAudio) and info["kind"] == "document":
                info["kind"] = "voice" if attr.voice else "audio"
        if type(doc.size) is int and 0 <= doc.size < 2**63:
            info["size_bytes"] = doc.size
        if isinstance(doc.mime_type, str) and re.fullmatch(r"[a-zA-Z0-9.+-]{1,32}/[a-zA-Z0-9.+-]{1,64}", doc.mime_type):
            info["mime_type"] = doc.mime_type
    return info


class BoundedPhotoBuffer(BytesIO):
    def __init__(self, limit, check_permission):
        super().__init__()
        self.limit = limit
        self.check_permission = check_permission

    def write(self, data):
        self.check_permission()
        if self.tell() + len(data) > self.limit:
            raise ToolDenied("PHOTO_PREVIEW_SIZE_EXCEEDED")
        return super().write(data)


def sanitized_preview(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_PHOTO_BYTES:
        raise ToolDenied("PHOTO_PREVIEW_SIZE_EXCEEDED")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=["JPEG"]) as original:
                w, h = original.size
                if (not 0 < w <= MAX_PHOTO_SIDE or not 0 < h <= MAX_PHOTO_SIDE
                        or w * h > MAX_PHOTO_PIXELS or getattr(original, "n_frames", 1) != 1):
                    raise ToolDenied("PHOTO_PREVIEW_DIMENSIONS_EXCEEDED")
                original.load()
                original.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
                with original.convert("RGB") as image:
                    image.info.clear()
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=82)
                    result = output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ToolDenied("PHOTO_PREVIEW_INVALID") from None
    if len(result) > MAX_PREVIEW_BYTES:
        raise ToolDenied("PHOTO_PREVIEW_SIZE_EXCEEDED")
    return result
