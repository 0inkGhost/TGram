"""Owner-managed local contact register. Records never grant access or initiate writes."""

import sqlite3

CONTACT_STATUSES = {"active", "paused", "withdrawn"}
CONTACT_DENIALS = {"paused": "CONTACT_PAUSED", "withdrawn": "CONTACT_CONSENT_WITHDRAWN"}
MAX_CONTACTS = 500


def _validate_pair(account_id, chat_id):
    if (type(account_id) is not int or type(chat_id) is not int
            or not 0 < account_id < 2**63 or not 0 < chat_id < 2**63 or account_id == chat_id):
        raise ValueError("CONTACT_INVALID")


def contact_denial(db, account_id, chat_id):
    if type(chat_id) is not int or chat_id <= 0 or chat_id == account_id:
        return None
    row = db.execute("SELECT status FROM work_contacts WHERE account_id=? AND chat_id=?",
                     (account_id, chat_id)).fetchone()
    return CONTACT_DENIALS.get(row["status"]) if row else None


class ContactBook:
    def __init__(self, store):
        self.store = store

    def add(self, account_id, chat_id, label, *, confirmed):
        _validate_pair(account_id, chat_id)
        if confirmed is not True or not isinstance(label, str):
            raise ValueError("CONTACT_CONSENT_REQUIRED")
        label = label.strip()
        if not 1 <= len(label) <= 64 or any(ord(ch) < 32 for ch in label):
            raise ValueError("CONTACT_LABEL_INVALID")
        with self.store.transaction(immediate=True) as db:
            if db.execute("SELECT COUNT(*) FROM work_contacts").fetchone()[0] >= MAX_CONTACTS:
                raise ValueError("CONTACT_LIMIT")
            if not db.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
                raise ValueError("CONTACT_ACCOUNT_NOT_FOUND")
            try:
                db.execute("INSERT INTO work_contacts(account_id,chat_id,label,status) VALUES (?,?,?,'active')",
                           (account_id, chat_id, label))
            except sqlite3.IntegrityError:
                raise ValueError("CONTACT_EXISTS") from None

    def set_status(self, account_id, chat_id, status, *, confirmed=False):
        _validate_pair(account_id, chat_id)
        if status not in CONTACT_STATUSES:
            raise ValueError("CONTACT_STATUS_INVALID")
        if status == "active" and confirmed is not True:
            raise ValueError("CONTACT_CONSENT_REQUIRED")
        with self.store.transaction(immediate=True) as db:
            changed = db.execute(
                """UPDATE work_contacts SET status=?, updated_at=CURRENT_TIMESTAMP,
                   consent_confirmed_at=CASE WHEN ?='active' THEN CURRENT_TIMESTAMP ELSE consent_confirmed_at END
                   WHERE account_id=? AND chat_id=?""",
                (status, status, account_id, chat_id),
            ).rowcount
            if not changed:
                raise ValueError("CONTACT_NOT_FOUND")
            if status in CONTACT_DENIALS:
                db.execute(
                    """UPDATE audit_log SET decision='ask_denied', reason=?, ok=0
                       WHERE account_id=? AND chat_id=? AND action='send'
                       AND ((decision='ask' AND ok IS NULL)
                            OR id IN (SELECT audit_id FROM confirmations WHERE status IN ('pending','approved')))""",
                    (CONTACT_DENIALS[status], account_id, chat_id),
                )
                db.execute(
                    """UPDATE confirmations SET status='denied' WHERE status IN ('pending','approved')
                       AND audit_id IN (SELECT id FROM audit_log WHERE account_id=? AND chat_id=? AND action='send')""",
                    (account_id, chat_id),
                )

    def list(self):
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT c.account_id, a.label AS account, c.chat_id, c.label, c.status,
                          c.consent_confirmed_at, c.updated_at,
                          (SELECT MAX(x.ts) FROM audit_log AS x WHERE x.account_id=c.account_id
                            AND x.chat_id=c.chat_id AND x.action='send' AND x.ok=1
                            AND x.tool IN ('send_message','business_reply')) AS last_confirmed_at,
                          (SELECT COUNT(*) FROM audit_log AS x WHERE x.account_id=c.account_id
                            AND x.chat_id=c.chat_id AND x.action='send' AND x.ok=1
                            AND x.tool IN ('send_message','business_reply')) AS confirmed_count,
                          latest.ts AS last_attempt_at,
                          CASE WHEN latest.id IS NULL THEN 'none'
                               WHEN latest.ok=1 THEN 'confirmed'
                               WHEN latest.ok IS NULL OR latest.reason IN ('TELEGRAM_WRITE_FAILED','WRITE_CANCELLED',
                                    'TELEGRAM_DELIVERY_UNCONFIRMED','TELEGRAM_SEND_RECEIPT_UNCERTAIN')
                                    THEN 'unconfirmed'
                               ELSE 'denied_or_failed' END AS last_outcome
                   FROM work_contacts AS c JOIN accounts AS a ON a.id=c.account_id
                   LEFT JOIN audit_log AS latest ON latest.id=(
                       SELECT x.id FROM audit_log AS x WHERE x.account_id=c.account_id
                       AND x.chat_id=c.chat_id AND x.action='send'
                       AND x.tool IN ('send_message','business_reply') ORDER BY x.id DESC LIMIT 1)
                   ORDER BY c.updated_at DESC, c.account_id, c.chat_id"""
            ).fetchall()
            return [dict(row) for row in rows]
