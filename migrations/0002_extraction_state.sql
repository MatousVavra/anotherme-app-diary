-- Extraction bookkeeping on the entry: which transcript revision was last extracted,
-- with which model, and whether it failed (retryable) or proposed items.
ALTER TABLE diary_entries ADD COLUMN extraction_state TEXT NOT NULL DEFAULT 'none';
ALTER TABLE diary_entries ADD COLUMN extraction_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE diary_entries ADD COLUMN extraction_model TEXT;
ALTER TABLE diary_entries ADD COLUMN extraction_error TEXT;
