"""Only native Telegram scheduled sends. Never fall back to an immediate send."""

import re
from datetime import UTC, datetime, timedelta

from telethon import types as T
from telethon import utils

from .read import ToolDenied


def delivery(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?(Z|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        raise ToolDenied("SCHEDULE_TIMEZONE_REQUIRED")
    try:
        when = datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        raise ToolDenied("INVALID_SCHEDULE") from None
    ahead = when - datetime.now(UTC)
    if not timedelta(minutes=1) <= ahead <= timedelta(days=365):
        raise ToolDenied("SCHEDULE_OUT_OF_RANGE")
    return when


def receipt(result, chat, when, count):
    ids = [
        u.message.id
        for u in getattr(result, "updates", ())
        if isinstance(u, T.UpdateNewScheduledMessage)
        and getattr(u.message, "peer_id", None)
        and utils.get_peer_id(u.message.peer_id) == chat
        and getattr(u.message, "date", None) == when
    ]
    if len(set(ids)) != count or len(ids) != count:
        raise ToolDenied("SCHEDULE_RECEIPT_UNCERTAIN")
    return {"status": "scheduled", "message_ids": ids, "schedule_at": when.isoformat()}


def warning(value):
    when = delivery(value)
    return (
        {}
        if when is None
        else {
            "time_utc": when.isoformat(),
            "notice": "Telegram отправит автоматически, даже если MCP выключен. Для отмены удалите из отложенных.",
        }
    )
