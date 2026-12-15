-- Diary-owned schema. Private entries live in the same table but only the explicit
-- private FTS index; ordinary search never joins them. Jobs are leased rows so a restart
-- recovers work instead of duplicating transcripts.
CREATE TABLE diary_entries (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    duration_seconds REAL,
    language TEXT,
    audio_path TEXT,
    audio_retained INTEGER NOT NULL DEFAULT 1,
    transcript TEXT NOT NULL DEFAULT '',
    transcript_revision INTEGER NOT NULL DEFAULT 0,
    processing_state TEXT NOT NULL,
    source_filename TEXT,
    source_mime TEXT,
    source_bytes INTEGER,
    source_sha256 TEXT,
    transcription_model TEXT,
    error_code TEXT,
    is_private INTEGER NOT NULL DEFAULT 0,
    last_external_disclosure_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX ix_diary_entries_recorded ON diary_entries (recorded_at);
CREATE INDEX ix_diary_entries_private ON diary_entries (is_private);

CREATE TABLE transcript_revisions (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES diary_entries(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    actor TEXT NOT NULL CHECK (actor IN ('user', 'transcription', 'import')),
    model TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX ix_transcript_revisions_entry ON transcript_revisions (entry_id, created_at);

CREATE TABLE extracted_items (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES diary_entries(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('commitment', 'date', 'person', 'follow_up', 'fact')),
    text TEXT NOT NULL,
    normalized_json TEXT NOT NULL DEFAULT '{}',
    source_passage TEXT NOT NULL,
    passage_start INTEGER NOT NULL,
    passage_end INTEGER NOT NULL,
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    state TEXT NOT NULL DEFAULT 'proposed'
        CHECK (state IN ('proposed', 'accepted', 'edited', 'rejected', 'private')),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX ix_extracted_items_entry ON extracted_items (entry_id, state);

CREATE TABLE transcription_jobs (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES diary_entries(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    model TEXT NOT NULL,
    job_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'leased', 'done', 'failed', 'cancelled')),
    lease_expires_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX ix_transcription_jobs_state ON transcription_jobs (state, lease_expires_at);

CREATE VIRTUAL TABLE entry_fts USING fts5(
    entry_id UNINDEXED, title, transcript, tokenize = 'unicode61'
);
CREATE VIRTUAL TABLE private_entry_fts USING fts5(
    entry_id UNINDEXED, title, transcript, tokenize = 'unicode61'
);
