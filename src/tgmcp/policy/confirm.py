import re
import secrets
import time

from .engine import PolicyEngine, _killswitch


class ConfirmationStore:
    def __init__(self, store, *, clock=time.time):
        self.store = store
        self.clock = clock
        self.policy = PolicyEngine(store)

    def begin(self, decision, digest, *, timeout):
        if decision.kind != "ask" or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("CONFIRMATION_REQUEST_INVALID")
        if type(timeout) is not int or timeout < 1:
            raise ValueError("CONFIRMATION_TIMEOUT_INVALID")
        request_id = secrets.token_urlsafe(24)
        with self.store.transaction(immediate=True) as db:
            if _killswitch(db):
                raise RuntimeError("KILLSWITCH_ACTIVE")
            audit = db.execute(
                """SELECT id FROM audit_log
                   WHERE id = ? AND decision = 'ask' AND account_id IS NOT NULL
                     AND action IN ('send', 'delete', 'manage')""",
                (decision.record_id,),
            ).fetchone()
            if audit is None:
                raise ValueError("CONFIRMATION_REQUEST_INVALID")
            db.execute(
                "INSERT INTO confirmations(id, audit_id, digest, expires_at) VALUES (?, ?, ?, ?)",
                (request_id, decision.record_id, digest, self.clock() + timeout),
            )
        return request_id

    def resolve(self, request_id, digest, *, approve):
        with self.store.transaction(immediate=True) as db:
            row = self._load_live(db, request_id, digest)
            if row is None or row["status"] != "pending":
                return False
            if _killswitch(db):
                self._settle(db, row, "denied", "ask_denied", "KILLSWITCH_ACTIVE")
                return False
            if approve is True:
                self._settle(db, row, "approved", "ask_approved", None)
            else:
                self._settle(db, row, "denied", "ask_denied", "OWNER_DECLINED")
            return True

    def consume(self, request_id, digest):
        with self.store.transaction(immediate=True) as db:
            row = self._load_live(db, request_id, digest)
            if row is None or row["status"] != "approved":
                return False
            reason = self.policy.recheck_confirmation(
                db, row["client_id"], row["account_id"], row["action"], row["chat_id"],
                approved=True, record_id=row["audit_id"],
            )
            if reason:
                self._settle(db, row, "denied", "ask_denied", reason)
                return False
            db.execute("UPDATE confirmations SET status = 'consumed' WHERE id = ?", (request_id,))
            return True

    def status(self, request_id, digest):
        with self.store.transaction(immediate=True) as db:
            row = self._load_live(db, request_id, digest)
            return row["status"] if row else None

    def expire(self, request_id, digest):
        with self.store.transaction(immediate=True) as db:
            row = self._load_live(db, request_id, digest)
            if row and row["status"] in {"pending", "approved"}:
                self._settle(db, row, "expired", "ask_timeout", "CONFIRMATION_EXPIRED")

    def cancel(self, request_id, digest, reason):
        with self.store.transaction(immediate=True) as db:
            row = self._load_live(db, request_id, digest)
            if row and row["status"] in {"pending", "approved"}:
                self._settle(db, row, "denied", "ask_denied", reason)

    def _load_live(self, db, request_id, digest):
        row = db.execute(
            """SELECT c.id, c.audit_id, c.expires_at, c.status,
                      a.client_id, a.account_id, a.action, a.chat_id
               FROM confirmations AS c JOIN audit_log AS a ON a.id = c.audit_id
               WHERE c.id = ? AND c.digest = ?""",
            (request_id, digest),
        ).fetchone()
        if row is None:
            return None
        if row["status"] in {"pending", "approved"} and row["expires_at"] <= self.clock():
            self._settle(db, row, "expired", "ask_timeout", "CONFIRMATION_EXPIRED")
            return dict(row) | {"status": "expired"}
        return row

    @staticmethod
    def _settle(db, row, status, decision, reason):
        db.execute("UPDATE confirmations SET status = ? WHERE id = ?", (status, row["id"]))
        db.execute(
            "UPDATE audit_log SET decision = ?, reason = ?, ok = ? WHERE id = ?",
            (decision, reason, None if status == "approved" else False, row["audit_id"]),
        )
