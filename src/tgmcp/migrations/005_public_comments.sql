BEGIN IMMEDIATE;
CREATE TABLE public_clients (
    client_id INTEGER PRIMARY KEY REFERENCES clients(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    channel_id INTEGER NOT NULL CHECK(channel_id < -1000000000000),
    post_id INTEGER NOT NULL CHECK(post_id BETWEEN 1 AND 2147483647)
);
CREATE TABLE public_replies (
    account_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    post_id INTEGER NOT NULL,
    comment_id INTEGER NOT NULL,
    PRIMARY KEY (account_id, channel_id, post_id, comment_id)
);
PRAGMA user_version = 5;
COMMIT;
