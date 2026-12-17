CREATE TABLE rules (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    action TEXT NOT NULL CHECK (action IN ('read', 'send', 'delete', 'manage')),
    mode TEXT NOT NULL CHECK (mode IN ('allow', 'ask', 'deny')),
    rate_per_hour INTEGER CHECK (rate_per_hour > 0),
    UNIQUE (client_id, account_id, action)
);

CREATE TABLE chat_allowlist (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    chat_id INTEGER NOT NULL CHECK (chat_id != 0),
    chat_title TEXT,
    UNIQUE (client_id, account_id, chat_id)
);

CREATE INDEX audit_rate_window ON audit_log(client_id, account_id, action, ts);
INSERT INTO rules(client_id, account_id, action, mode)
    SELECT clients.id, accounts.id, 'read', 'allow' FROM clients CROSS JOIN accounts;
UPDATE accounts SET status = 'ready' WHERE status = 'offline';
PRAGMA user_version = 2;
