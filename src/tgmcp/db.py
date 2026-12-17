import hmac
import re
import secrets
import sqlite3
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

MIGRATIONS = ("001_init.sql", "002_policy.sql", "003_confirmations.sql", "004_agent_sessions.sql",
              "005_public_comments.sql", "006_owner_chat.sql", "007_bound_history.sql",
              "008_isolate_bound_history_credentials.sql", "009_work_contacts.sql")


_SEARCH_NAME = "[public-search] "


def _search_verifier(account_id, token):
    # Keep the existing v8 TEXT(64) contract. Neither this verifier nor a
    # typed search bearer is accepted by the legacy SHA-256 lookup.
    prefix = f"ps1:{account_id:016x}:"
    digest = sha256(b"tgmcp:public-search:v1\0" + prefix.encode("ascii") + token.encode("ascii"))
    return prefix + urlsafe_b64encode(digest.digest()).decode("ascii").rstrip("=")


def _bound_token_digest(legacy_digest):
    # The extra domain permits migrating v7 verifiers without recovering bearer secrets.
    if not isinstance(legacy_digest, str):
        return None
    return sha256(b"tgmcp:bound-history:v1\0" + legacy_digest.encode("utf-8")).digest()


class Account(NamedTuple):
    id: int
    slot: int
    label: str
    session_enc: bytes


def _account_label(label):
    label = label.strip()
    if not 1 <= len(label) <= 64 or label.startswith(("@", "+")):
        raise ValueError("ACCOUNT_LABEL_INVALID")
    return label


def _available_slot(db, label):
    if db.execute("SELECT 1 FROM accounts WHERE label = ?", (label,)).fetchone():
        raise ValueError("ACCOUNT_LABEL_IN_USE")
    used = {row["slot"] for row in db.execute("SELECT slot FROM accounts")}
    slot = next((number for number in range(1, 4) if number not in used), None)
    if slot is None:
        raise ValueError("ACCOUNT_LIMIT")
    return slot, not used


class Store:
    def __init__(self, path: Path, *, existing_only=False):
        self.existing_only = existing_only
        self.path = path.resolve(strict=existing_only)
        if existing_only:
            with self.transaction() as db:
                db.execute("SELECT client_id,account_id,peer_id,token_digest FROM bound_history_clients LIMIT 0")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction(immediate=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= len(MIGRATIONS):
                raise RuntimeError("DATABASE_VERSION_UNSUPPORTED")
            # v7 shipped in two branches. Preserve contacts on the desktop branch.
            if version == 7 and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bound_history_clients'"
            ).fetchone():
                db.execute("SELECT account_id,chat_id,status FROM work_contacts LIMIT 0")
                version = 6
            for name in MIGRATIONS[version:]:
                self._migrate(db, name)

    @staticmethod
    def _migrate(db, name):
        if name == "008_isolate_bound_history_credentials.sql":
            db.create_function("bound_token_digest", 1, _bound_token_digest, deterministic=True)
        migration = Path(__file__).with_name("migrations") / name
        statement = ""
        for line in migration.read_text(encoding="utf-8").splitlines():
            statement += line + "\n"
            if sqlite3.complete_statement(statement):
                if statement.strip() not in {"BEGIN IMMEDIATE;", "COMMIT;"}:
                    db.execute(statement)
                statement = ""
        if statement.strip():
            raise RuntimeError("DATABASE_MIGRATION_INVALID")

    @contextmanager
    def transaction(self, *, immediate=False):
        db = (sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)
              if self.existing_only else sqlite3.connect(self.path))
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.row_factory = sqlite3.Row
            with db:
                if immediate:
                    db.execute("BEGIN IMMEDIATE")
                if self.existing_only and db.execute("PRAGMA user_version").fetchone()[0] != len(MIGRATIONS):
                    raise ValueError("SEARCH_STORE_VERSION_UNSUPPORTED")
                yield db
        finally:
            db.close()

    def create_client(self, name):
        return self._create_client(name, None)

    @staticmethod
    def _search_account(db, client_id):
        """None for ordinary clients, 0 for an unusable or inconsistent search binding."""
        row = db.execute("SELECT name,token_hash,blocked FROM clients WHERE id=?", (client_id,)).fetchone()
        if not row:
            return 0
        named = row["name"].startswith(_SEARCH_NAME)
        # Names alone are not permissions. Old v8 allowed the same display prefix.
        if not row["token_hash"].startswith("ps1:"):
            return None
        match = re.fullmatch(r"ps1:([0-9a-f]{16}):[a-zA-Z0-9_-]{43}", row["token_hash"])
        if not named or not match or row["blocked"]:
            return 0
        account_id = int(match[1], 16)
        if not 0 < account_id < 2**63:
            return 0
        rule = db.execute(
            """SELECT 1 FROM rules JOIN accounts ON accounts.id = rules.account_id
               WHERE client_id=? AND account_id=? AND action='read'""", (client_id, account_id),
        ).fetchone()
        return account_id if rule else 0

    def search_account(self, client_id):
        with self.transaction() as db:
            return self._search_account(db, client_id)

    @staticmethod
    def _search_client(db, token):
        if not isinstance(token, str) or not re.fullmatch(r"ps1\.[0-9a-f]{16}\.[a-zA-Z0-9_-]{43}", token):
            return None
        account_id = int(token[4:20], 16)
        if not 0 < account_id < 2**63:
            return None
        found = db.execute("SELECT id FROM clients WHERE token_hash=? AND blocked=0",
                           (_search_verifier(account_id, token),)).fetchone()
        if found and Store._search_account(db, found["id"]) == account_id:
            return found["id"]
        return None

    def search_receiver_proof(self, challenge, peer_port):
        """Prove possession of the scoped verifier on this TCP connection. No authorization."""
        if (not isinstance(challenge, str) or not re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{64}", challenge)
                or type(peer_port) is not int or not 1 <= peer_port <= 65535):
            return None
        nonce, tag = challenge.split(".")
        # The port is taken from the accepted socket, never from a forwarded header.
        channel = f"{nonce}:{peer_port}".encode("ascii")
        with self.transaction() as db:
            for cid, value in db.execute("SELECT id,token_hash FROM clients WHERE blocked=0 AND token_hash GLOB 'ps1:*'"):
                if not value.isascii():
                    continue
                verifier = value.encode("ascii")
                received = hmac.digest(verifier, b"note:client:v1:" + channel, "sha256").hex()
                if hmac.compare_digest(received, tag) and self._search_account(db, cid):
                    return hmac.digest(verifier, b"tgmcp:receiver:v1:" + channel, "sha256").hex()
        return None

    def retire_search_clients_for_downgrade(self):
        """Explicit offline prerequisite for returning to stock v8, including unpublished keys."""
        with self.transaction(immediate=True) as db:
            count = db.execute("UPDATE clients SET blocked=1,token_hint='----' "
                               "WHERE token_hash GLOB 'ps1:*' AND blocked=0").rowcount
            if db.execute("SELECT 1 FROM clients WHERE token_hash GLOB 'ps1:*' AND blocked=0").fetchone():
                raise ValueError("SEARCH_CLIENT_STILL_ACTIVE")
        return count

    def search_binding(self, token, name):
        """Check local delivery without marking the client as used."""
        with self.transaction() as db:
            cid = self._search_client(db, token)
            if cid is None or not db.execute("SELECT 1 FROM clients WHERE id=? AND name=?",
                                             (cid, _SEARCH_NAME + name)).fetchone():
                return None
            return cid, self._search_account(db, cid)

    def recover_search_delivery(self, name, pending_token, previous_token, *, discard):
        """Serialize with issuance. Never recreate or replace a revoked/foreign binding."""
        with self.transaction(immediate=True) as db:
            row = db.execute("SELECT id FROM clients WHERE name=?", (_SEARCH_NAME + name,)).fetchone()
            if row:
                if self._search_client(db, pending_token) == row["id"]:
                    return "committed"
                if (self._search_client(db, previous_token) != row["id"]
                        or pending_token[4:20] != previous_token[4:20]):
                    raise ValueError("SEARCH_DELIVERY_CONFLICT")
            elif previous_token is not None or self._search_client(db, pending_token) is not None:
                raise ValueError("SEARCH_DELIVERY_CONFLICT")
            discard()
            return "rolled_back"

    def create_search_client(self, name, account_id, *, deliver):
        if (type(account_id) is not int or not 0 < account_id < 2**63 or not callable(deliver)
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 64 - len(_SEARCH_NAME)):
            raise ValueError("SEARCH_CREDENTIAL_INVALID")
        token = f"ps1.{account_id:016x}." + secrets.token_urlsafe(32)
        with self.transaction(immediate=True) as db:
            if not db.execute("SELECT 1 FROM accounts WHERE id=? AND status IN ('ready','online')",
                              (account_id,)).fetchone():
                raise ValueError("SEARCH_ACCOUNT_UNAVAILABLE")
            cid = db.execute("INSERT INTO clients(name,token_hash,token_hint) VALUES (?,?,?)",
                             (_SEARCH_NAME + name.strip(), _search_verifier(account_id, token), "SRCH")).lastrowid
            db.execute("INSERT INTO rules(client_id,account_id,action,mode) VALUES (?,?,'read','allow')",
                       (cid, account_id))
            deliver(token)
            return cid

    def rotate_search_client(self, client_id, account_id, *, deliver, expected_token=None):
        if type(account_id) is not int or not 0 < account_id < 2**63 or not callable(deliver):
            raise ValueError("SEARCH_CREDENTIAL_INVALID")
        with self.transaction(immediate=True) as db:
            if (self._search_account(db, client_id) != account_id
                    or (expected_token is not None and self._search_client(db, expected_token) != client_id)):
                raise ValueError("SEARCH_CLIENT_UNAVAILABLE")
            token = f"ps1.{account_id:016x}." + secrets.token_urlsafe(32)
            db.execute("UPDATE clients SET token_hash=?,last_used_at=NULL WHERE id=?",
                       (_search_verifier(account_id, token), client_id))
            deliver(token)
            return client_id

    def create_public_client(self, name, label, channel_id, post_id):
        if (type(channel_id) is not int or not -(2**63) <= channel_id < -1000000000000
                or type(post_id) is not int or not 0 < post_id <= 2147483647):
            raise ValueError("PUBLIC_THREAD_INVALID")
        return self._create_client(name, (_account_label(label), channel_id, post_id))

    def create_bound_history_client(self, name, account_id, peer_id, *, deliver=None):
        """Provision one private-peer metadata client and return its bearer or delivery receipt ID."""
        if (type(account_id) is not int or not 0 < account_id < 2**63
                or type(peer_id) is not int or not 0 < peer_id < 2**63 or peer_id == account_id):
            raise ValueError("BOUND_HISTORY_ID_INVALID")
        return self._create_client(name, None, bound_history=(account_id, peer_id), deliver=deliver)

    def _create_client(self, name, scope, *, bound_history=None, deliver=None):
        name = name.strip()
        if not 1 <= len(name) <= 64 or name.startswith(_SEARCH_NAME):
            raise ValueError("CLIENT_NAME_INVALID")
        token = secrets.token_urlsafe(32)
        digest = sha256(token.encode("ascii")).hexdigest()
        # The old lookup compares lowercase hex. The placeholder can never match it.
        legacy_hash = digest if bound_history is None else "bound-history:" + secrets.token_hex(25)
        with self.transaction(immediate=True) as db:
            row = db.execute(
                "INSERT INTO clients(name, token_hash, token_hint) VALUES (?, ?, ?)",
                (name, legacy_hash, token[-4:]),
            )
            client = row.lastrowid
            if bound_history is not None:
                account_id, peer_id = bound_history
                if not db.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
                    raise ValueError("ACCOUNT_NOT_FOUND")
                db.execute(
                    """INSERT INTO bound_history_clients(client_id, account_id, peer_id, token_digest)
                       VALUES (?, ?, ?, ?)""", (client, account_id, peer_id, _bound_token_digest(digest)),
                )
                db.execute(
                    """INSERT INTO rules(client_id, account_id, action, mode, rate_per_hour)
                       VALUES (?, ?, 'read', 'allow', 12)""", (client, account_id),
                )
                db.execute("INSERT INTO chat_allowlist(client_id, account_id, chat_id) VALUES (?, ?, ?)",
                           (client, account_id, peer_id))
            elif scope is None:
                db.execute(
                    """INSERT INTO rules(client_id, account_id, action, mode)
                       SELECT ?, accounts.id, 'read', 'allow' FROM accounts""", (client,),
                )
            else:
                label, channel, post = scope
                account = db.execute("SELECT id FROM accounts WHERE label = ?", (label,)).fetchone()
                if account is None:
                    raise ValueError("ACCOUNT_NOT_FOUND")
                account_id = account["id"]
                db.execute("INSERT INTO public_clients VALUES (?, ?, ?, ?)", (client, account_id, channel, post))
                db.executemany("INSERT INTO rules(client_id, account_id, action, mode) VALUES (?, ?, ?, ?)",
                               ((client, account_id, "read", "allow"), (client, account_id, "send", "ask")))
                db.execute("INSERT INTO chat_allowlist(client_id, account_id, chat_id) VALUES (?, ?, ?)",
                           (client, account_id, channel))
            if deliver is not None:
                deliver(token)
        return token if deliver is None else client

    def bound_history_scope(self, client_id):
        with self.transaction() as db:
            return self._bound_history_scope(db, client_id)

    def set_bound_history_username(self, client_id, username):
        username = username.removeprefix("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", username):
            raise ValueError("BOUND_HISTORY_USERNAME_INVALID")
        with self.transaction(immediate=True) as db:
            if not db.execute(
                """SELECT 1 FROM bound_history_clients AS b JOIN clients AS c ON c.id = b.client_id
                   WHERE b.client_id = ? AND c.blocked = 0""",
                (client_id,),
            ).fetchone():
                raise ValueError("BOUND_HISTORY_CLIENT_UNAVAILABLE")
            db.execute(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (f"bound_history_username:{client_id}", username.lower()),
            )

    def bound_history_username(self, client_id):
        with self.transaction() as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = ?", (f"bound_history_username:{client_id}",),
            ).fetchone()
            return row["value"] if row else None

    @staticmethod
    def _bound_history_scope(db, client_id):
        row = db.execute("SELECT account_id, peer_id FROM bound_history_clients WHERE client_id = ?",
                         (client_id,)).fetchone()
        return tuple(row) if row else None

    def public_scope(self, client_id):
        with self.transaction() as db:
            return self._public_scope(db, client_id)

    def configure_owner_chat(self, label, chat_id, topic_id, style):
        if (type(chat_id) is not int or not -(2**63) <= chat_id < 0
                or type(topic_id) is not int or not 0 <= topic_id <= 2147483647
                or not isinstance(style, str) or not 1 <= len(style.strip()) <= 500):
            raise ValueError("OWNER_CHAT_INVALID")
        with self.transaction(immediate=True) as db:
            account = db.execute("SELECT id FROM accounts WHERE label = ?", (_account_label(label),)).fetchone()
            if account is None:
                raise ValueError("ACCOUNT_NOT_FOUND")
            old = db.execute("SELECT account_id, client_id FROM owner_chat_routes WHERE chat_id = ? AND topic_id = ?",
                             (chat_id, topic_id)).fetchone()
            if old is not None:
                if old["account_id"] != account["id"]:
                    raise ValueError("OWNER_CHAT_ACCOUNT_ALREADY_BOUND")
                db.execute("UPDATE owner_chat_routes SET style = ? WHERE chat_id = ? AND topic_id = ?",
                           (style.strip(), chat_id, topic_id))
                db.execute("UPDATE clients SET blocked = 0 WHERE id = ?", (old["client_id"],))
                return
            name = f"Вызов в Telegram {chat_id}/{topic_id}"
            client = db.execute("INSERT INTO clients(name, token_hash, token_hint) VALUES (?, ?, '----')",
                                (name, secrets.token_hex(32))).lastrowid
            db.execute("INSERT INTO owner_chat_routes VALUES (?, ?, ?, ?, ?)",
                       (chat_id, topic_id, account["id"], client, style.strip()))
            db.execute("INSERT INTO rules(client_id, account_id, action, mode, rate_per_hour) VALUES (?, ?, 'send', 'ask', 6)",
                       (client, account["id"]))
            db.execute("INSERT INTO chat_allowlist(client_id, account_id, chat_id) VALUES (?, ?, ?)",
                       (client, account["id"], chat_id))

    def owner_chat(self, chat_id, topic_id):
        with self.transaction() as db:
            row = db.execute("""SELECT client_id, style FROM owner_chat_routes
                             JOIN clients ON clients.id = client_id
                             WHERE chat_id = ? AND topic_id = ? AND clients.blocked = 0""",
                             (chat_id, topic_id)).fetchone()
            return tuple(row) if row else None

    def disable_owner_chat(self, chat_id, topic_id):
        with self.transaction(immediate=True) as db:
            count = db.execute("""UPDATE clients SET blocked = 1 WHERE id = (
                                    SELECT client_id FROM owner_chat_routes WHERE chat_id = ? AND topic_id = ?
                                 )""", (chat_id, topic_id)).rowcount
            if not count:
                raise ValueError("OWNER_CHAT_NOT_FOUND")

    @staticmethod
    def _owner_scope(db, client_id):
        row = db.execute("SELECT account_id, chat_id, topic_id FROM owner_chat_routes WHERE client_id = ?",
                         (client_id,)).fetchone()
        return tuple(row) if row else None

    @staticmethod
    def _public_scope(db, client_id):
        row = db.execute("SELECT account_id, channel_id, post_id FROM public_clients WHERE client_id = ?",
                         (client_id,)).fetchone()
        return tuple(row) if row else None

    def authenticate(self, token):
        if isinstance(token, str) and token.startswith("ps1."):
            with self.transaction(immediate=True) as db:
                cid = self._search_client(db, token)
                if cid is not None:
                    db.execute("UPDATE clients SET last_used_at=CURRENT_TIMESTAMP WHERE id=?", (cid,))
                return cid
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            return None
        digest = sha256(token.encode("ascii")).hexdigest()
        with self.transaction() as db:
            row = db.execute(
                """UPDATE clients SET last_used_at = CURRENT_TIMESTAMP
                   WHERE id = COALESCE(
                       (SELECT client_id FROM bound_history_clients WHERE token_digest = ?),
                       (SELECT id FROM clients AS ordinary WHERE token_hash = ?
                          AND NOT EXISTS (SELECT 1 FROM bound_history_clients WHERE client_id = ordinary.id))
                   ) AND blocked = 0
                     AND NOT EXISTS (SELECT 1 FROM owner_chat_routes WHERE client_id = clients.id)
                   RETURNING id""",
                (_bound_token_digest(digest), digest),
            ).fetchone()
            if row and self._search_account(db, row["id"]) is None:
                return row["id"]
            return None

    def block_client(self, client_id):
        with self.transaction() as db:
            db.execute("UPDATE clients SET blocked = 1 WHERE id = ?", (client_id,))

    def confirmation_seconds(self, default=60):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'confirmation_seconds'").fetchone()
        if row and row["value"].isascii() and row["value"].isdigit() and len(row["value"]) <= 3:
            seconds = int(row["value"])
            if 15 <= seconds <= 180:
                return seconds
        return default

    def dashboard_port(self):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'dashboard_port'").fetchone()
        if row and row["value"].isascii() and row["value"].isdigit() and len(row["value"]) <= 5:
            port = int(row["value"])
            if 1024 <= port <= 65535:
                return port
        return 8765

    def set_dashboard_settings(self, seconds, port):
        if type(seconds) is not int or not 15 <= seconds <= 180:
            raise ValueError("CONFIRMATION_TIMEOUT_INVALID")
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("PORT_INVALID")
        with self.transaction() as db:
            db.executemany(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (("confirmation_seconds", str(seconds)), ("dashboard_port", str(port))),
            )

    def list_clients(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                """SELECT id, name, token_hint, blocked, last_used_at FROM clients
                   WHERE NOT EXISTS (SELECT 1 FROM owner_chat_routes WHERE client_id = clients.id) ORDER BY name"""
            )]

    def rotate_client(self, client_id, *, revoke=False):
        return self._rotate_client(client_id, revoke=revoke)

    def rotate_bound_history_client(self, client_id, *, deliver):
        if not callable(deliver):
            raise ValueError("BOUND_HISTORY_CREDENTIAL_DELIVERY_REQUIRED")  # noqa: TRY004
        return self._rotate_client(client_id, deliver=deliver, require_bound=True)

    def _rotate_client(self, client_id, *, revoke=False, deliver=None, require_bound=False):
        token = secrets.token_urlsafe(32)
        digest = sha256(token.encode("ascii")).hexdigest()
        hint = "----" if revoke else token[-4:]
        with self.transaction(immediate=True) as db:
            if self._search_account(db, client_id) is not None:
                if not revoke or require_bound:
                    raise ValueError("SEARCH_CLIENT_SECURE_ROTATION_REQUIRED")
                if not db.execute("UPDATE clients SET blocked=1,token_hint='----' WHERE id=?", (client_id,)).rowcount:
                    raise ValueError("CLIENT_NOT_FOUND")
                return None
            if self._bound_history_scope(db, client_id) is not None:
                if not require_bound and not revoke:
                    raise ValueError("BOUND_HISTORY_CREDENTIAL_DELIVERY_REQUIRED")
                if require_bound and db.execute("SELECT blocked FROM clients WHERE id = ?",
                                                (client_id,)).fetchone()["blocked"]:
                    raise ValueError("CLIENT_BLOCKED")
                db.execute("UPDATE bound_history_clients SET token_digest = ? WHERE client_id = ?",
                           (None if revoke else _bound_token_digest(digest), client_id))
                db.execute(
                    """UPDATE clients SET token_hint = ?, last_used_at = NULL,
                                          blocked = CASE WHEN ? THEN 1 ELSE blocked END WHERE id = ?""",
                    (hint, revoke, client_id),
                )
            else:
                if require_bound:
                    raise ValueError("BOUND_HISTORY_CLIENT_NOT_FOUND")
                changed = db.execute(
                    """UPDATE clients SET token_hash = ?, token_hint = ?, last_used_at = NULL,
                                          blocked = CASE WHEN ? THEN 1 ELSE blocked END WHERE id = ?""",
                    (digest, hint, revoke, client_id),
                ).rowcount
                if not changed:
                    raise ValueError("CLIENT_NOT_FOUND")
            if deliver is not None:
                deliver(token)
        return None if revoke or deliver is not None else token

    def audit(self, tool, decision, *, client_id=None, account_id=None, reason=None, ok=None, action=None):
        with self.transaction() as db:
            record = db.execute(
                """INSERT INTO audit_log(tool, action, client_id, account_id, decision, reason, ok)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tool, action or ("connect" if tool == "mcp_http" else "read"),
                 client_id, account_id, decision, reason, ok),
            )
            return record.lastrowid

    def finish_audit(self, record_id, *, ok, reason=None):
        with self.transaction() as db:
            db.execute(
                "UPDATE audit_log SET ok = ?, reason = COALESCE(reason, ?) WHERE id = ?",
                (ok, reason, record_id),
            )

    def add_account(self, label, user_id, username, session_enc, *,
                    phone_masked=None, phone_digest=None):
        label = _account_label(label)
        with self.transaction(immediate=True) as db:
            slot, is_default = _available_slot(db, label)
            db.execute(
                """INSERT INTO accounts(id, slot, label, username, session_enc, phone_masked,
                                        phone_digest, is_default, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ready')""",
                (user_id, slot, label, username, session_enc, phone_masked, phone_digest, is_default),
            )
            db.execute(
                """INSERT INTO rules(client_id, account_id, action, mode)
                   SELECT clients.id, ?, 'read', 'allow' FROM clients
                   WHERE clients.token_hash NOT GLOB 'ps1:*'
                     AND NOT EXISTS (SELECT 1 FROM public_clients WHERE client_id = clients.id)
                     AND NOT EXISTS (SELECT 1 FROM owner_chat_routes WHERE client_id = clients.id)
                     AND NOT EXISTS (SELECT 1 FROM bound_history_clients WHERE client_id = clients.id)""",
                (user_id,),
            )

    def check_enrollment(self, label):
        label = _account_label(label)
        with self.transaction() as db:
            _available_slot(db, label)

    def update_account(self, account_id, operation, *, label=""):
        with self.transaction(immediate=True) as db:
            row = db.execute("SELECT status FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if row is None:
                raise ValueError("ACCOUNT_NOT_FOUND")
            if operation == "rename":
                db.execute("UPDATE accounts SET label = ? WHERE id = ?", (_account_label(label), account_id))
            elif operation in {"read-only", "by-rule"}:
                db.execute("UPDATE accounts SET read_only = ? WHERE id = ?", (operation == "read-only", account_id))
            elif operation == "default":
                db.execute("UPDATE accounts SET is_default = 0 WHERE is_default = 1")
                db.execute("UPDATE accounts SET is_default = 1 WHERE id = ?", (account_id,))
            elif operation in {"pause", "enable"}:
                db.execute("UPDATE accounts SET status = ? WHERE id = ?",
                           ("paused" if operation == "pause" else "ready", account_id))
            elif operation in {"require-confirmation", "confirmation-by-rule"}:
                db.execute(
                    """INSERT INTO settings(key, value) VALUES (?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                    (f"require_confirmation:{account_id}", "1" if operation == "require-confirmation" else "0"),
                )
            else:
                raise ValueError("ACCOUNT_OPERATION_INVALID")

    def account(self, selector):
        columns = "id, slot, label, session_enc"
        with self.transaction() as db:
            if selector is None:
                row = db.execute(f"SELECT {columns} FROM accounts WHERE is_default = 1").fetchone()
            elif type(selector) is int:
                row = db.execute(f"SELECT {columns} FROM accounts WHERE id = ?", (selector,)).fetchone()
            elif selector.startswith("@"):
                row = db.execute(
                    f"SELECT {columns} FROM accounts WHERE username = ?", (selector[1:],)
                ).fetchone()
            else:
                row = db.execute(
                    f"SELECT {columns} FROM accounts WHERE label = ?", (selector,)
                ).fetchone()
            return Account(*row) if row else None

    def account_by_phone(self, digest):
        with self.transaction() as db:
            row = db.execute(
                "SELECT id, slot, label, session_enc FROM accounts WHERE phone_digest = ?",
                (digest,),
            ).fetchone()
            return Account(*row) if row else None

    def list_accounts(self):
        with self.transaction() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT id, slot, label, username, phone_masked, read_only, is_default, status,
                              COALESCE(s.value = '1', 0) AS requires_confirmation
                       FROM accounts AS a LEFT JOIN settings AS s ON s.key = 'require_confirmation:' || a.id
                       ORDER BY slot"""
                )
            ]
