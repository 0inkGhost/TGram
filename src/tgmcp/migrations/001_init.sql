BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    slot INTEGER NOT NULL UNIQUE CHECK (slot BETWEEN 1 AND 3),
    label TEXT NOT NULL UNIQUE COLLATE NOCASE,
    username TEXT UNIQUE COLLATE NOCASE,
    phone_masked TEXT,
    phone_digest BLOB UNIQUE,
    session_enc BLOB NOT NULL CHECK (length(session_enc) > 0),
    read_only INTEGER NOT NULL DEFAULT 1 CHECK (read_only IN (0, 1)),
    is_default INTEGER NOT NULL CHECK (is_default IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'offline',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS accounts_default ON accounts(is_default) WHERE is_default = 1;

CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    token_hash TEXT NOT NULL UNIQUE CHECK (length(token_hash) = 64),
    token_hint TEXT NOT NULL CHECK (length(token_hint) = 4),
    blocked INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    client_id INTEGER REFERENCES clients(id),
    account_id INTEGER REFERENCES accounts(id),
    action TEXT NOT NULL,
    tool TEXT NOT NULL,
    chat_id INTEGER,
    decision TEXT NOT NULL,
    reason TEXT,
    args_summary TEXT,
    ok INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

PRAGMA user_version = 1;
COMMIT;
