"""Bounded, owner-staged media and explicit Telegram UTF-16 entities."""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from urllib.parse import urlsplit

from telethon import types

from .read import ToolDenied

MAX_ASSET_BYTES = 64 * 1024 * 1024
MIME_TYPES = {"apk": "application/vnd.android.package-archive", "jpg": "image/jpeg",
              "jpeg": "image/jpeg", "png": "image/png", "mp4": "video/mp4"}
ENTITY_TYPES = {"bold": types.MessageEntityBold, "italic": types.MessageEntityItalic,
                "code": types.MessageEntityCode, "text_url": types.MessageEntityTextUrl,
                "custom_emoji": types.MessageEntityCustomEmoji}


@dataclass(frozen=True)
class Attachment:
    filename: str
    mime_type: str
    sha256: str
    data: bytes


@dataclass(frozen=True)
class SavedPost:
    text: str
    entities: tuple
    attachment: Attachment | None
    existing: tuple | None = None

    def approval_text(self):
        lines = [self.text, "\nОформление:"]
        for entity in self.entities:
            spec = entity.to_dict()
            spec.pop("_", None)
            lines.append(type(entity).__name__ + ": " + json.dumps(spec, ensure_ascii=False))
        if self.attachment:
            asset = self.attachment
            lines += [f"\nФайл: {asset.filename} ({len(asset.data)} байт; {asset.mime_type})",
                      f"SHA-256: {asset.sha256}"]
        if self.existing:
            old_text, kind, media_id, old_entities_hash = self.existing
            lines += [f"\nПредыдущая подпись ({kind} ID {media_id}):", old_text,
                      f"SHA-256 прежних сущностей: {old_entities_hash}"]
        return "\n".join(lines)


def validate_post(text, entities, attachment):
    try:
        if not isinstance(text, str) or not isinstance(entities, list) or len(entities) > 24:
            raise ValueError
        raw = text.encode("utf-16-le")
        if len(raw) > (2048 if attachment is not None else 8192) or (not text.strip() and attachment is None):
            raise ValueError
        if attachment is not None:
            validate_asset(attachment)
        result = []
        ranges = []
        for entity in entities:
            if not isinstance(entity, dict):
                raise TypeError
            kind = entity.get("type")
            if kind not in ENTITY_TYPES:
                raise ValueError
            extra = {"text_url": {"url"}, "custom_emoji": {"document_id"}}.get(kind, set())
            if set(entity) != {"type", "offset", "length"} | extra:
                raise ValueError
            start, length = entity["offset"], entity["length"]
            if type(start) is not int or type(length) is not int or start < 0 or length <= 0:
                raise ValueError
            end = start + length
            if end * 2 > len(raw) or any(start < b and end > a for a, b in ranges):
                raise ValueError
            raw[:start * 2].decode("utf-16-le")
            raw[start * 2:end * 2].decode("utf-16-le")
            args = [start, length]
            if kind == "text_url":
                url = entity["url"]
                if not isinstance(url, str) or len(url) > 512 or any(c.isspace() or ord(c) < 32 for c in url):
                    raise ValueError
                parsed = urlsplit(url)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError
                args.append(url)
            elif kind == "custom_emoji":
                doc = entity["document_id"]
                if not isinstance(doc, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", doc) or int(doc) >= 2**63:
                    raise ValueError
                args.append(int(doc))
            result.append(ENTITY_TYPES[kind](*args))
            ranges.append((start, end))
        return tuple(sorted(result, key=lambda e: e.offset))
    except (ValueError, UnicodeError, TypeError, KeyError):
        raise ToolDenied("INVALID_POST_ARGUMENTS") from None


def validate_asset(asset, *, formats=MIME_TYPES):
    if not isinstance(asset, dict) or set(asset) != {"filename", "sha256"}:
        raise ValueError
    name, digest = asset["filename"], asset["sha256"]
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", name)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", name.split(".", 1)[0], re.IGNORECASE)
            or name.rsplit(".", 1)[-1].lower() not in formats
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError


def _reparse(info):
    return bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def read_attachment(root, asset, *, formats=MIME_TYPES):
    """Never resolve caller paths, never return bytes through MCP, snapshot before confirmation."""
    validate_asset(asset, formats=formats)
    filename, digest = asset["filename"], asset["sha256"]
    path = root / filename
    try:
        directory = root.lstat()
        initial = path.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or _reparse(directory)
                or not stat.S_ISREG(initial.st_mode) or _reparse(initial) or initial.st_nlink != 1
                or not 0 < initial.st_size <= MAX_ASSET_BYTES):
            raise ToolDenied("ASSET_NOT_ALLOWED")
        with path.open("rb") as source:
            opened = os.fstat(source.fileno())
            if (not stat.S_ISREG(opened.st_mode) or _reparse(opened) or opened.st_nlink != 1
                    or (opened.st_dev, opened.st_ino, opened.st_size) != (initial.st_dev, initial.st_ino, initial.st_size)):
                raise ToolDenied("ASSET_CHANGED")
            data = source.read(MAX_ASSET_BYTES + 1)
        if len(data) != initial.st_size or hashlib.sha256(data).hexdigest() != digest:
            raise ToolDenied("ASSET_HASH_MISMATCH")
    except OSError:
        raise ToolDenied("ASSET_UNAVAILABLE") from None
    return Attachment(filename, formats[filename.rsplit(".", 1)[-1].lower()], digest, data)
