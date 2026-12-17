BEGIN IMMEDIATE;
CREATE TABLE agent_sessions (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    workspace TEXT NOT NULL,
    thread_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX agent_sessions_owner ON agent_sessions(owner_id, workspace, id);
PRAGMA user_version = 4;
COMMIT;
