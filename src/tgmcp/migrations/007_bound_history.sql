BEGIN IMMEDIATE;
CREATE TABLE bound_history_clients (
    client_id INTEGER PRIMARY KEY REFERENCES clients(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    peer_id INTEGER NOT NULL CHECK (peer_id > 0 AND peer_id <> account_id)
);
PRAGMA user_version = 7;
COMMIT;
