BEGIN IMMEDIATE;
CREATE TABLE owner_chat_routes (
    chat_id INTEGER NOT NULL CHECK (chat_id < 0),
    topic_id INTEGER NOT NULL CHECK (topic_id BETWEEN 0 AND 2147483647),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    client_id INTEGER NOT NULL UNIQUE REFERENCES clients(id),
    style TEXT NOT NULL,
    PRIMARY KEY (chat_id, topic_id)
);
CREATE TABLE owner_chat_attempts (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
PRAGMA user_version = 6;
COMMIT;
