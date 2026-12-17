from time import time
from typing import NamedTuple

from ..contact_book import contact_denial
from .limits import (
    MAX_DAILY_WRITES,
    daily_reservation_allowed,
    daily_write_limit,
    daily_write_used,
    delivery_fits,
    exhausted,
    flood_delay,
)

ACTIONS = {"read", "send", "delete", "manage"}
MODES = {"allow", "ask", "deny"}
PUBLIC_TOOLS = {"list_public_comments": "read", "reply_public_comment": "send"}
PUBLIC_LIMITS = {"read": 12, "send": 4}
BOUND_HISTORY_TOOL = "get_bound_history_metadata"
PUBLIC_CHANNEL_SEARCH = "search_public_channels"


class Decision(NamedTuple):
    kind: str
    reason: str | None
    record_id: int


def _killswitch(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'killswitch'").fetchone()
    return row is not None and row["value"] != "0"


def _client_denial(db, client_id):
    if not db.execute("SELECT 1 FROM clients WHERE id = ? AND blocked = 0", (client_id,)).fetchone():
        return "CLIENT_DENIED"
    return "KILLSWITCH_ACTIVE" if _killswitch(db) else None


class PolicyEngine:
    def __init__(self, store):
        self.store = store

    def set_killswitch(self, active):
        with self.store.transaction(immediate=True) as db:
            db.execute(
                """INSERT INTO settings(key, value) VALUES ('killswitch', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                ("1" if active else "0",),
            )
            if active:
                db.execute("""INSERT INTO settings(key, value) VALUES ('killswitch_generation', '1')
                              ON CONFLICT(key) DO UPDATE SET value = CAST(settings.value AS INTEGER) + 1""")
                db.execute(
                    """UPDATE audit_log SET decision = 'ask_denied', reason = 'KILLSWITCH_ACTIVE', ok = 0
                       WHERE id IN (SELECT audit_id FROM confirmations WHERE status IN ('pending', 'approved'))"""
                )
                db.execute(
                    "UPDATE confirmations SET status = 'denied' WHERE status IN ('pending', 'approved')"
                )

    def killswitch_active(self):
        with self.store.transaction() as db:
            return _killswitch(db)

    @staticmethod
    def killswitch_generation(db):
        row = db.execute("SELECT value FROM settings WHERE key = 'killswitch_generation'").fetchone()
        return row["value"] if row else "0"

    def daily_write_status(self):
        with self.store.transaction() as db:
            db.execute("BEGIN")
            return daily_write_limit(db), daily_write_used(db)

    def daily_write_report(self):
        with self.store.transaction() as db:
            db.execute("BEGIN")
            limit = daily_write_limit(db)
            used = daily_write_used(db)
            outcomes = db.execute(
                """SELECT COUNT(CASE WHEN ok = 1 THEN 1 END) AS confirmed,
                          COUNT(CASE WHEN ok = 0 THEN 1 END) AS unsuccessful,
                          COUNT(CASE WHEN ok IS NULL THEN 1 END) AS unconfirmed
                   FROM audit_log WHERE action = 'send' AND ts > datetime('now', '-24 hours')"""
            ).fetchone()
            return {"limit": limit, "used": used, **dict(outcomes)}

    def set_daily_write_limit(self, limit):
        if type(limit) is not int or not 0 <= limit <= MAX_DAILY_WRITES:
            raise ValueError("DAILY_WRITE_LIMIT_INVALID")
        with self.store.transaction(immediate=True) as db:
            db.execute(
                """INSERT INTO settings(key, value) VALUES ('daily_write_limit', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (str(limit),),
            )

    def set_rule(self, client_id, account_id, action, mode, *, rate_per_hour=None):
        if action not in ACTIONS or mode not in MODES:
            raise ValueError("RULE_INVALID")
        if rate_per_hour is not None and (type(rate_per_hour) is not int or rate_per_hour <= 0):
            raise ValueError("RATE_LIMIT_INVALID")
        with self.store.transaction(immediate=True) as db:
            search = self.store._search_account(db, client_id)
            if search is not None and (not search or search != account_id or action != "read"):
                raise ValueError("SEARCH_SCOPE_DENIED")
            db.execute(
                """INSERT INTO rules(client_id, account_id, action, mode, rate_per_hour)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(client_id, account_id, action) DO UPDATE SET
                      mode = excluded.mode, rate_per_hour = excluded.rate_per_hour""",
                (client_id, account_id, action, mode, rate_per_hour),
            )

    def allow_chat(self, client_id, account_id, chat_id):
        if type(chat_id) is not int or not -(2**63) <= chat_id < 2**63 or chat_id == 0:
            raise ValueError("CHAT_ID_INVALID")
        with self.store.transaction(immediate=True) as db:
            if self.store._search_account(db, client_id) is not None:
                raise ValueError("SEARCH_SCOPE_DENIED")
            db.execute(
                """INSERT INTO chat_allowlist(client_id, account_id, chat_id)
                   VALUES (?, ?, ?) ON CONFLICT(client_id, account_id, chat_id) DO NOTHING""",
                (client_id, account_id, chat_id),
            )

    def set_saved_post_confirmation(self, client_id, account_id, *, required):
        """Local owner choice; never exposed as an MCP tool. Only rich own-Saved operations."""
        if type(required) is not bool:
            raise ValueError("SAVED_POST_CONFIRMATION_INVALID")
        with self.store.transaction(immediate=True) as db:
            if (not db.execute("SELECT 1 FROM clients WHERE id=? AND blocked=0", (client_id,)).fetchone()
                    or not db.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone()):
                raise ValueError("SAVED_POST_SCOPE_DENIED")
            if not required and (self.store._public_scope(db, client_id) or self.store._owner_scope(db, client_id)
                    or self.store._bound_history_scope(db, client_id)
                    or not db.execute("SELECT 1 FROM chat_allowlist WHERE client_id=? AND account_id=? AND chat_id=?",
                                      (client_id, account_id, account_id)).fetchone()):
                raise ValueError("SAVED_POST_SCOPE_DENIED")
            db.execute("""INSERT INTO settings(key, value) VALUES (?, ?)
                          ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                       (f"saved_post_no_prompt:{client_id}:{account_id}", "0" if required else "1"))

    def _saved_post_no_prompt(self, db, client_id, account_id, chat_id):
        return (account_id == chat_id and account_id is not None
                and self.store._search_account(db, client_id) is None
                and self.store._public_scope(db, client_id) is None
                and self.store._owner_scope(db, client_id) is None
                and self.store._bound_history_scope(db, client_id) is None
                and db.execute("SELECT 1 FROM settings WHERE key=? AND value='1'",
                               (f"saved_post_no_prompt:{client_id}:{account_id}",)).fetchone() is not None)

    def recheck_saved_post_without_prompt(self, db, client_id, account_id, chat_id, *, record_id=None):
        if not self._saved_post_no_prompt(db, client_id, account_id, chat_id):
            return "CONFIRMATION_REQUIRED"
        # The explicitly configured owner exception replaces the per-message popup, not the write rules.
        return self.recheck_confirmation(db, client_id, account_id, "send", chat_id,
                                         approved=True, record_id=record_id)

    def retain_flood_wait(self, account_id, seconds):
        with self.store.transaction(immediate=True) as db:
            db.execute(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE
                   SET value = MAX(CAST(settings.value AS REAL), CAST(excluded.value AS REAL))""",
                (f"write_pause:{account_id}", str(time() + seconds)),
            )

    def flood_wait(self, account_id):
        with self.store.transaction() as db:
            return flood_delay(db, account_id)

    @staticmethod
    def _record(db, kind, reason, *, client_id, account_id, action, tool, chat_id=None):
        cursor = db.execute(
            """INSERT INTO audit_log(client_id, account_id, action, tool, chat_id, decision, reason, ok)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (None if reason == "CLIENT_DENIED" else client_id, account_id,
             action, tool, chat_id, kind, reason, False if kind == "deny" else None),
        )
        return Decision(kind, reason, cursor.lastrowid)

    def check(self, client_id, account_id, action, tool, *, chat_id=None, public_post=None, reply_to=None,
              owner_topic=None, force_confirmation=False, units=1, delivery_at=None):
        with self.store.transaction(immediate=True) as db:
            reason = _client_denial(db, client_id)
            profile = db.execute(
                "SELECT read_only, status FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            kind = "deny"
            if reason is None:
                scope = self.store._public_scope(db, client_id)
                owner_scope = self.store._owner_scope(db, client_id)
                public_tool = PUBLIC_TOOLS.get(tool)
                bound_scope = self.store._bound_history_scope(db, client_id)
                search = self.store._search_account(db, client_id)
                if search is not None:
                    if (not search or search != account_id or action != "read" or tool != PUBLIC_CHANNEL_SEARCH
                            or chat_id is not None or public_post is not None or reply_to is not None
                            or owner_topic is not None or scope or owner_scope or bound_scope):
                        reason = "SEARCH_SCOPE_DENIED"
                    else:
                        kind, reason = self._decide(db, client_id, account_id, action, None, profile)
                elif bound_scope is not None or tool == BOUND_HISTORY_TOOL:
                    if action != "read" or tool != BOUND_HISTORY_TOOL or bound_scope != (account_id, chat_id):
                        reason = "BOUND_HISTORY_SCOPE_DENIED"
                    else:
                        kind, reason = self._decide(
                            db, client_id, account_id, action, chat_id, profile, bound_history=True,
                        )
                elif (owner_scope is not None or owner_topic is not None) and (
                    owner_scope != (account_id, chat_id, owner_topic) or tool != "send_message"
                    or action != "send" or owner_topic is None
                ):
                    reason = "OWNER_CHAT_DENIED"
                elif (scope is not None or public_tool is not None) and (
                    scope != (account_id, chat_id, public_post) or public_tool != action
                ):
                    reason = "PUBLIC_SCOPE_DENIED"
                else:
                    kind, reason = self._decide(db, client_id, account_id, action, chat_id, profile)
                    if tool in {"send_saved_post", "edit_saved_post"} and kind != "deny":
                        if action != "send" or chat_id != account_id:
                            kind, reason = "deny", "SAVED_MESSAGES_ONLY"
                        else:
                            kind = "allow" if self._saved_post_no_prompt(db, client_id, account_id, chat_id) else "ask"
                    if owner_scope is not None and kind != "deny":
                        if exhausted(db, client_id, account_id, "send", 6):
                            kind, reason = "deny", "RATE_LIMIT"
                        elif db.execute("SELECT 1 FROM owner_chat_attempts WHERE chat_id = ? AND message_id = ?",
                                        (chat_id, reply_to)).fetchone():
                            kind, reason = "deny", "OWNER_REPLY_ALREADY_ATTEMPTED"
                        else:
                            kind = "ask"
                    if scope is not None and kind != "deny":
                        if exhausted(db, client_id, account_id, action, PUBLIC_LIMITS[action]):
                            kind, reason = "deny", "RATE_LIMIT"
                        elif action == "send":
                            if db.execute(
                                """SELECT 1 FROM public_replies
                                   WHERE account_id = ? AND channel_id = ? AND post_id = ? AND comment_id = ?""",
                                (account_id, chat_id, public_post, reply_to),
                            ).fetchone():
                                kind, reason = "deny", "PUBLIC_REPLY_ALREADY_ATTEMPTED"
                            else:
                                kind = "ask"
            if force_confirmation and kind == "allow" and action != "read":
                kind = "ask"
            if kind != "deny" and units != 1:
                if tool != "forward_messages" or action != "send" or not 2 <= units <= 20:
                    kind, reason = "deny", "INVALID_BATCH"
                elif daily_write_used(db) + units > daily_write_limit(db):
                    kind, reason = "deny", "DAILY_WRITE_LIMIT"
                else:
                    limit = db.execute(
                        "SELECT rate_per_hour FROM rules WHERE client_id=? AND account_id=? AND action=?",
                        (client_id, account_id, action),
                    ).fetchone()[0]
                    if limit is not None and exhausted(db, client_id, account_id, action, limit - units + 1):
                        kind, reason = "deny", "RATE_LIMIT"
            if kind != "deny" and action == "send" and not delivery_fits(db, delivery_at, units):
                kind, reason = "deny", "DELIVERY_LIMIT"
            decision = self._record(
                db, kind, reason, client_id=client_id, account_id=account_id if profile else None,
                action=action, tool=tool, chat_id=chat_id,
            )
            if (units != 1 or delivery_at is not None) and kind != "deny":
                summary = str(units) if delivery_at is None else f"{units}@{delivery_at}"
                db.execute("UPDATE audit_log SET args_summary=? WHERE id=?", (summary, decision.record_id))
            return decision

    def check_work_draft(self, client_id, account_id, chat_id):
        with self.store.transaction(immediate=True) as db:
            reason = _client_denial(db, client_id)
            profile = db.execute("SELECT read_only, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if reason is None:
                if (self.store._search_account(db, client_id) is not None
                        or self.store._bound_history_scope(db, client_id) is not None
                        or self.store._public_scope(db, client_id) is not None
                        or self.store._owner_scope(db, client_id) is not None):
                    reason = "DRAFT_SCOPE_DENIED"
                else:
                    mode, reason = self._decide(db, client_id, account_id, "read", chat_id, profile, check_rate=False)
                    if mode != "allow":
                        reason = reason or "CONFIRMATION_REQUIRED"
                    else:
                        mode, reason = self._decide(db, client_id, account_id, "send", chat_id, profile,
                                                    check_rate=False)
                        if mode == "deny":
                            reason = reason or "RULE_DENIED"
            return self._record(db, "deny" if reason else "allow", reason, client_id=client_id,
                                account_id=account_id if profile else None, action="draft",
                                tool="prepare_work_draft", chat_id=chat_id)

    def _decide(self, db, client_id, account_id, action, chat_id, profile, *, check_rate=True, bound_history=False):
        if action not in ACTIONS:
            return "deny", "TOOL_NOT_ALLOWED"
        if profile is None:
            return "deny", "ACCOUNT_NOT_FOUND"
        if profile["status"] not in {"ready", "online"}:
            return "deny", "ACCOUNT_OFFLINE"
        if profile["read_only"] and action != "read":
            return "deny", "ACCOUNT_READ_ONLY"
        rule = db.execute(
            """SELECT mode, rate_per_hour FROM rules
               WHERE client_id = ? AND account_id = ? AND action = ?""",
            (client_id, account_id, action),
        ).fetchone()
        if rule is None or rule["mode"] == "deny":
            return "deny", "RULE_DENIED"
        dynamic = False
        if (action != "read" or bound_history) and (
            type(chat_id) is not int or not db.execute(
                "SELECT 1 FROM chat_allowlist WHERE client_id = ? AND account_id = ? AND chat_id = ?",
                (client_id, account_id, chat_id),
            ).fetchone()
        ):
            hub = getattr(self.store, "live_hub", None)
            if bound_history or not hub or not hub.permits(db, client_id, account_id, chat_id):
                return "deny", "CHAT_NOT_ALLOWED"
            dynamic = True
        if action == "send" and (reason := contact_denial(db, account_id, chat_id)):
            return "deny", reason
        if (action != "read" or bound_history) and flood_delay(db, account_id):
            return "deny", "TELEGRAM_FLOOD_WAIT"
        if check_rate and exhausted(db, client_id, account_id, action, rule["rate_per_hour"]):
            return "deny", "RATE_LIMIT"
        if action == "send" and check_rate and daily_write_used(db) >= daily_write_limit(db):
            return "deny", "DAILY_WRITE_LIMIT"
        if action == "send" and rule["mode"] == "allow" and db.execute(
            "SELECT 1 FROM settings WHERE key = ? AND value = '1'", (f"require_confirmation:{account_id}",),
        ).fetchone():
            return "ask", None
        return ("ask" if dynamic else rule["mode"]), None

    def recheck_search(self, client_id, account_id):
        with self.store.transaction() as db:
            reason = _client_denial(db, client_id)
            if reason:
                return reason
            if self.store._search_account(db, client_id) != account_id:
                return "SEARCH_SCOPE_DENIED"
            profile = db.execute("SELECT read_only,status FROM accounts WHERE id=?", (account_id,)).fetchone()
            mode, reason = self._decide(db, client_id, account_id, "read", None, profile, check_rate=False)
            return "CONFIRMATION_REQUIRED" if mode == "ask" else reason

    def recheck_bound_history(self, client_id, account_id, peer_id):
        with self.store.transaction() as db:
            reason = _client_denial(db, client_id)
            if reason:
                return reason
            if self.store._bound_history_scope(db, client_id) != (account_id, peer_id):
                return "BOUND_HISTORY_SCOPE_DENIED"
            profile = db.execute("SELECT read_only, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
            mode, reason = self._decide(
                db, client_id, account_id, "read", peer_id, profile, check_rate=False, bound_history=True,
            )
            return "CONFIRMATION_REQUIRED" if mode == "ask" else reason

    def recheck_confirmation(self, db, client_id, account_id, action, chat_id, *, approved, record_id=None):
        reason = _client_denial(db, client_id)
        if reason:
            return reason
        profile = db.execute("SELECT read_only, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if self.store._search_account(db, client_id) is not None:
            return "SEARCH_SCOPE_DENIED"
        if self.store._bound_history_scope(db, client_id) is not None:
            return "BOUND_HISTORY_SCOPE_DENIED"
        mode, reason = self._decide(db, client_id, account_id, action, chat_id, profile, check_rate=False)
        if mode == "ask" and not approved:
            return "CONFIRMATION_REQUIRED"
        if (reason is None and action == "send" and record_id is not None
                and not daily_reservation_allowed(db, record_id)):
            return "DAILY_WRITE_LIMIT"
        return reason

    def reserve_public_reply(self, client_id, account_id, channel_id, post_id, comment_id, *, record_id=None):
        with self.store.transaction(immediate=True) as db:
            reason = self.recheck_confirmation(db, client_id, account_id, "send", channel_id,
                                               approved=True, record_id=record_id)
            if reason:
                return reason
            if self.store._public_scope(db, client_id) != (account_id, channel_id, post_id):
                return "PUBLIC_SCOPE_DENIED"
            created = db.execute(
                "INSERT OR IGNORE INTO public_replies VALUES (?, ?, ?, ?)",
                (account_id, channel_id, post_id, comment_id),
            ).rowcount
            return None if created else "PUBLIC_REPLY_ALREADY_ATTEMPTED"

    def reserve_owner_reply(self, client_id, account_id, chat_id, topic_id, message_id, *, record_id=None):
        with self.store.transaction(immediate=True) as db:
            reason = self.recheck_confirmation(db, client_id, account_id, "send", chat_id,
                                               approved=True, record_id=record_id)
            if reason:
                return reason
            if self.store._owner_scope(db, client_id) != (account_id, chat_id, topic_id):
                return "OWNER_CHAT_DENIED"
            created = db.execute("INSERT OR IGNORE INTO owner_chat_attempts VALUES (?, ?)",
                                 (chat_id, message_id)).rowcount
            return None if created else "OWNER_REPLY_ALREADY_ATTEMPTED"

    @staticmethod
    def _business_denial(db, owner_id, generation):
        if _killswitch(db):
            return "KILLSWITCH_ACTIVE"
        settings = dict(db.execute(
            "SELECT key, value FROM settings WHERE key IN ('bot_enabled','bot_owner','bot_autoreply_generation')"
        ))
        if settings.get("bot_enabled") != "1" or settings.get("bot_owner") != str(owner_id):
            return "BOT_OWNER_DENIED"
        if generation is not None and settings.get("bot_autoreply_generation") != generation:
            return "AUTOREPLY_DISABLED"
        profile = db.execute("SELECT read_only, status FROM accounts WHERE id = ?", (owner_id,)).fetchone()
        if profile is None or profile["status"] not in {"ready", "online"}:
            return "ACCOUNT_OFFLINE"
        if profile["read_only"]:
            return "ACCOUNT_READ_ONLY"
        return None

    def business_reply_allowed(self, owner_id, generation, *, chat_id=None, record_id=None):
        with self.store.transaction() as db:
            if record_id is not None:
                record = db.execute("SELECT account_id, chat_id, tool FROM audit_log WHERE id=?", (record_id,)).fetchone()
                if (record is None or record["account_id"] != owner_id or record["tool"] != "business_reply"
                        or (chat_id is not None and chat_id != record["chat_id"])):
                    return False
                chat_id = record["chat_id"]
            return (self._business_denial(db, owner_id, generation) is None
                    and contact_denial(db, owner_id, chat_id) is None
                    and (record_id is None or daily_reservation_allowed(db, record_id)))

    def business_autoreply_generation(self):
        with self.store.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'bot_autoreply_generation'").fetchone()
            return row["value"] if row else ""

    def reserve_business_reply(self, owner_id, chat_id, message_id, generation):
        with self.store.transaction(immediate=True) as db:
            reason = self._business_denial(db, owner_id, generation) or contact_denial(db, owner_id, chat_id)
            if reason is None and daily_write_used(db) >= daily_write_limit(db):
                reason = "DAILY_WRITE_LIMIT"
            if reason is None:
                counts = db.execute(
                    """SELECT COUNT(*) AS total, COUNT(CASE WHEN chat_id = ? AND
                              ts >= datetime('now', '-1 minute') THEN 1 END) AS recent
                       FROM audit_log WHERE tool = 'business_reply' AND account_id = ? AND decision = 'allow'
                            AND ts >= datetime('now', '-1 hour')""",
                    (chat_id, owner_id),
                ).fetchone()
                if counts["total"] >= 30 or counts["recent"] >= 6:
                    reason = "RATE_LIMIT"
                else:
                    created = db.execute("INSERT OR IGNORE INTO owner_chat_attempts VALUES (?, ?)",
                                         (chat_id, message_id)).rowcount
                    if not created:
                        reason = "OWNER_REPLY_ALREADY_ATTEMPTED"
            return self._record(db, "deny" if reason else "allow", reason, client_id=None, account_id=owner_id,
                                action="send", tool="business_reply", chat_id=chat_id)

    def accounts(self, client_id):
        with self.store.transaction(immediate=True) as db:
            reason = _client_denial(db, client_id)
            if reason is None and self.store._search_account(db, client_id) is not None:
                reason = "SEARCH_SCOPE_DENIED"
            if reason is None and self.store._owner_scope(db, client_id) is not None:
                reason = "OWNER_CHAT_DENIED"
            if reason is None and self.store._public_scope(db, client_id) is not None:
                reason = "PUBLIC_SCOPE_DENIED"
            if reason is None and self.store._bound_history_scope(db, client_id) is not None:
                reason = "BOUND_HISTORY_SCOPE_DENIED"
            decision = self._record(
                db, "deny" if reason else "allow", reason, client_id=client_id,
                account_id=None, action="read", tool="list_accounts",
            )
            if reason:
                return decision, []
            rows = db.execute(
                """SELECT a.id, a.slot, a.label, a.username, a.phone_masked,
                          a.read_only, a.is_default, a.status
                   FROM accounts AS a
                   JOIN rules AS r ON r.account_id = a.id
                   WHERE r.client_id = ? AND r.action = 'read' AND r.mode = 'allow'
                   ORDER BY a.slot""",
                (client_id,),
            )
            accounts = [dict(row) for row in rows]
            db.execute("UPDATE audit_log SET ok = 1 WHERE id = ?", (decision.record_id,))
            return decision, accounts
