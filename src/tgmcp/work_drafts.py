import asyncio
from secrets import token_urlsafe
from threading import RLock

from .read import ToolDenied
from .write import _chat_id

MAX_DRAFTS = 20


class WorkDrafts:
    """Local, volatile review queue. Only the owner panel can submit a draft."""

    def __init__(self, writer):
        self.writer = writer
        self.reader = writer.reader
        self.store = writer.store
        self._items = {}
        self._lock = RLock()

    def prepare(self, client, account, chat, text):
        profile = self.reader.resolve_account(account)
        try:
            chat_id = _chat_id(chat, profile)
            if (chat_id is None or not isinstance(text, str) or not text.strip()
                    or len(text.encode("utf-16-le")) > 8192):
                raise ValueError
        except (ValueError, UnicodeError):
            self.store.audit("prepare_work_draft", "deny", client_id=client,
                             action="draft", reason="INVALID_ARGUMENTS", ok=False)
            raise ToolDenied("INVALID_ARGUMENTS") from None
        with self._lock:
            decision = self.reader.policy.check_work_draft(client, profile.id if profile else None, chat_id)
            if decision.kind != "allow":
                raise ToolDenied(decision.reason)
            if len(self._items) >= MAX_DRAFTS:
                self.store.finish_audit(decision.record_id, ok=False, reason="DRAFT_QUEUE_FULL")
                raise ToolDenied("DRAFT_QUEUE_FULL")
            if any(row["account_id"] == profile.id and row["chat_id"] == chat_id
                   and row["status"] in {"draft", "sending"} for row in self._items.values()):
                self.store.finish_audit(decision.record_id, ok=False, reason="DRAFT_ALREADY_EXISTS")
                raise ToolDenied("DRAFT_ALREADY_EXISTS")
            draft_id = token_urlsafe(18)
            self._items[draft_id] = {
                "draft_id": draft_id, "client_id": client, "account_id": profile.id,
                "account": profile.label, "chat_id": chat_id, "text": text, "status": "draft",
            }
            self.store.finish_audit(decision.record_id, ok=True)
        return {"status": "draft", "draft_id": draft_id}

    def list(self):
        with self._lock:
            return [dict(row) for row in self._items.values()]

    def dismiss(self, draft_id):
        with self._lock:
            item = self._items.get(draft_id)
            if item is None or item["status"] == "sending":
                raise ToolDenied("DRAFT_UNAVAILABLE")
            del self._items[draft_id]

    async def send(self, draft_id):
        with self._lock:
            item = self._items.get(draft_id)
            if item is None or item["status"] != "draft":
                raise ToolDenied("DRAFT_NOT_PENDING")
            item["status"] = "sending"
            selected = dict(item)
        result = {"status": "unconfirmed"}
        try:
            decision = self.reader.policy.check_work_draft(
                selected["client_id"], selected["account_id"], selected["chat_id"],
            )
            if decision.kind != "allow":
                result = {"status": "failed", "reason": decision.reason}
            else:
                self.store.finish_audit(decision.record_id, ok=True)
                response = await self.writer.send_message(
                    selected["client_id"], selected["account_id"], str(selected["chat_id"]), selected["text"],
                )
                if response.get("status") == "sent":
                    result = {"status": "sent", "message_id": response["message_id"]}
                else:
                    result = {"status": "failed", "reason": "RATE_LIMITED"}
        except ToolDenied as error:
            reason = str(error)
            if reason in {"TELEGRAM_WRITE_FAILED", "WRITE_CANCELLED"}:
                result = {"status": "unconfirmed"}
            else:
                result = {"status": "failed", "reason": "WRITE_DENIED"}
        except asyncio.CancelledError:
            raise
        except Exception:  # No retry after an uncertain delivery.
            pass
        finally:
            with self._lock:
                item.update(result)
        return result
