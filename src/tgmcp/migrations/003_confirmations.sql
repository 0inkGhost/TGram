CREATE TABLE confirmations (
    id TEXT PRIMARY KEY,
    audit_id INTEGER NOT NULL UNIQUE REFERENCES audit_log(id),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'consumed'))
);

PRAGMA user_version = 3;
