-- Enable Banking account linking, atomic entry-reference tracking, sync run history, and alerts.

CREATE TABLE IF NOT EXISTS enable_banking_accounts (
    account_uid          TEXT PRIMARY KEY,
    account_id           INTEGER NOT NULL REFERENCES accounts(account_id),
    identification_hash  TEXT,
    canonical_number     TEXT,
    display_name         TEXT,
    last_booked_date     TEXT,
    last_success_at      TEXT,
    last_error_code      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    retry_after_utc      TEXT,
    created_at           TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at           TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS enable_banking_accounts_account_id_idx
    ON enable_banking_accounts(account_id);

CREATE TABLE IF NOT EXISTS enable_banking_entry_refs (
    account_key     TEXT NOT NULL,
    entry_reference TEXT NOT NULL,
    transaction_id  INTEGER NOT NULL REFERENCES transactions(transaction_id) ON DELETE CASCADE,
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (account_key, entry_reference)
);

CREATE INDEX IF NOT EXISTS enable_banking_entry_refs_tx_idx
    ON enable_banking_entry_refs(transaction_id);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at            TEXT NOT NULL,
    finished_at           TEXT,
    trigger               TEXT NOT NULL,
    status                TEXT NOT NULL,
    accounts_attempted    INTEGER NOT NULL DEFAULT 0,
    accounts_succeeded    INTEGER NOT NULL DEFAULT 0,
    transactions_imported INTEGER NOT NULL DEFAULT 0,
    duplicates_skipped    INTEGER NOT NULL DEFAULT 0,
    error_code            TEXT,
    error_summary         TEXT
);

CREATE INDEX IF NOT EXISTS sync_runs_started_at_idx
    ON sync_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS sync_alerts (
    alert_key        TEXT PRIMARY KEY,
    severity         TEXT NOT NULL,
    title            TEXT NOT NULL,
    message          TEXT NOT NULL,
    first_seen_at    TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    last_notified_at TEXT,
    acknowledged_at  TEXT,
    resolved_at      TEXT,
    occurrence_count INTEGER NOT NULL DEFAULT 1
);
