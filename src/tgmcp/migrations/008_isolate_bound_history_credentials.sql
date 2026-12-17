BEGIN IMMEDIATE;

ALTER TABLE bound_history_clients ADD COLUMN token_digest BLOB
    CHECK (token_digest IS NULL OR (typeof(token_digest) = 'blob' AND length(token_digest) = 32));
CREATE UNIQUE INDEX bound_history_token_digest ON bound_history_clients(token_digest);

UPDATE bound_history_clients
SET token_digest = (
    SELECT bound_token_digest(token_hash) FROM clients
    WHERE id = bound_history_clients.client_id AND blocked = 0
);
UPDATE clients SET token_hash = 'bound-history:' || lower(hex(randomblob(25)))
WHERE id IN (SELECT client_id FROM bound_history_clients);

-- A legacy process can still hold a Store on this database. Its generic
-- rotation must fail closed even if it enrolls or lists the same client ID.
CREATE TRIGGER bound_history_legacy_hash_immutable
BEFORE UPDATE OF token_hash ON clients
WHEN OLD.token_hash GLOB 'bound-history:*' AND NEW.token_hash IS NOT OLD.token_hash
BEGIN
    SELECT RAISE(ABORT, 'BOUND_HISTORY_LEGACY_HASH_IMMUTABLE');
END;

CREATE TRIGGER bound_history_requires_isolated_credential
BEFORE INSERT ON bound_history_clients
WHEN NOT EXISTS (
    SELECT 1 FROM clients WHERE id = NEW.client_id AND token_hash GLOB 'bound-history:*'
)
BEGIN
    SELECT RAISE(ABORT, 'BOUND_HISTORY_LEGACY_HASH_FORBIDDEN');
END;

CREATE TRIGGER bound_history_scope_immutable
BEFORE UPDATE OF client_id, account_id, peer_id ON bound_history_clients
WHEN NEW.client_id <> OLD.client_id OR NEW.account_id <> OLD.account_id OR NEW.peer_id <> OLD.peer_id
BEGIN
    SELECT RAISE(ABORT, 'BOUND_HISTORY_SCOPE_IMMUTABLE');
END;

PRAGMA user_version = 8;
COMMIT;
