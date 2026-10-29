-- Dedicated schema; no browser/anon access. Backend credentials only.
CREATE SCHEMA IF NOT EXISTS settlement;
REVOKE ALL ON SCHEMA settlement FROM PUBLIC, anon, authenticated;
CREATE TABLE IF NOT EXISTS settlement.tasks (
    id text PRIMARY KEY,
    owner_id text NOT NULL,
    document text NOT NULL CHECK (octet_length(document) <= 3000000)
);
CREATE INDEX IF NOT EXISTS tasks_owner ON settlement.tasks(owner_id);
CREATE TABLE IF NOT EXISTS settlement.objects (
    id text PRIMARY KEY,
    owner_id text NOT NULL,
    task_id text NOT NULL,
    path text UNIQUE NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 1 AND 4000000),
    state text NOT NULL CHECK (state IN ('pending','attached','deleting')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS objects_cleanup ON settlement.objects(state, created_at);
CREATE INDEX IF NOT EXISTS objects_task ON settlement.objects(task_id,owner_id);
CREATE TABLE IF NOT EXISTS settlement.files (
    id text PRIMARY KEY,
    task_id text NOT NULL REFERENCES settlement.tasks(id) ON DELETE CASCADE,
    owner_id text NOT NULL,
    name text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('internal','settlement','contract')),
    object_id text UNIQUE NOT NULL REFERENCES settlement.objects(id)
);
CREATE TABLE IF NOT EXISTS settlement.ai_usage (
    day date NOT NULL,
    scope text NOT NULL,
    used integer NOT NULL CHECK (used >= 0),
    PRIMARY KEY(day,scope)
);
ALTER TABLE settlement.tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE settlement.files ENABLE ROW LEVEL SECURITY;
ALTER TABLE settlement.objects ENABLE ROW LEVEL SECURITY;
ALTER TABLE settlement.ai_usage ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON ALL TABLES IN SCHEMA settlement FROM PUBLIC, anon, authenticated;
