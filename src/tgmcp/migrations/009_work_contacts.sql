BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS work_contacts (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    chat_id INTEGER NOT NULL CHECK (chat_id > 0 AND chat_id != account_id),
    label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 64),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'withdrawn')),
    consent_confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (account_id, chat_id)
);
CREATE INDEX IF NOT EXISTS audit_contact_lookup ON audit_log(account_id, chat_id, action, tool, id);
PRAGMA user_version = 9;
COMMIT;
