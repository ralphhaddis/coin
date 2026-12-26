PRAGMA foreign_keys = ON;

CREATE TABLE accounts (
    account_id      INTEGER PRIMARY KEY,
    account_number  TEXT NOT NULL UNIQUE,
    account_name    TEXT NOT NULL
);

CREATE TABLE categories (
    category_id     INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('spending', 'income', 'transfer'))
);

CREATE TABLE imports (
    import_id       INTEGER PRIMARY KEY,
    filename        TEXT NOT NULL,
    file_sha256     TEXT NOT NULL UNIQUE,
    imported_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    row_count       INTEGER NOT NULL CHECK (row_count >= 0)
);

CREATE TABLE transactions (
    transaction_id      INTEGER PRIMARY KEY,
    account_id          INTEGER NOT NULL REFERENCES accounts(account_id),
    import_id           INTEGER NOT NULL REFERENCES imports(import_id),
    source_row_number   INTEGER NOT NULL CHECK (source_row_number > 0),

    transaction_date    TEXT NOT NULL,
    transaction_type    TEXT NOT NULL,
    raw_description     TEXT NOT NULL,
    amount_pence        INTEGER NOT NULL,
    balance_pence       INTEGER,

    category_id         INTEGER REFERENCES categories(category_id),
    category_source     TEXT NOT NULL DEFAULT 'unreviewed'
                        CHECK (category_source IN
                               ('unreviewed', 'manual', 'rule', 'training_lookup', 'model')),
    review_required     INTEGER NOT NULL DEFAULT 1
                        CHECK (review_required IN (0, 1)),
    classification_confidence REAL
                        CHECK (classification_confidence IS NULL OR
                               (classification_confidence >= 0 AND classification_confidence <= 1)),
    classification_model TEXT,

    UNIQUE (import_id, source_row_number)
);

CREATE INDEX transactions_date_idx
    ON transactions(transaction_date);

CREATE INDEX transactions_account_date_idx
    ON transactions(account_id, transaction_date);

CREATE INDEX transactions_category_idx
    ON transactions(category_id);

CREATE INDEX transactions_review_pending_idx
    ON transactions(transaction_date DESC, transaction_id DESC)
    WHERE review_required = 1 OR category_id IS NULL;

CREATE INDEX transactions_confirmed_spend_idx
    ON transactions(category_id, transaction_date DESC)
    WHERE review_required = 0 AND amount_pence < 0;

CREATE TABLE training_imports (
    training_import_id INTEGER PRIMARY KEY,
    filename           TEXT NOT NULL,
    file_sha256        TEXT NOT NULL UNIQUE,
    imported_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    row_count          INTEGER NOT NULL CHECK (row_count >= 0)
);

CREATE TABLE training_examples (
    example_id          INTEGER PRIMARY KEY,
    training_import_id   INTEGER NOT NULL REFERENCES training_imports(training_import_id),
    source_row_number   INTEGER NOT NULL CHECK (source_row_number > 0),
    transaction_date    TEXT,
    description         TEXT NOT NULL,
    description_key     TEXT NOT NULL,
    amount_pence        INTEGER,
    account_name        TEXT,
    account_name_key    TEXT,
    source_category     TEXT NOT NULL,
    category_id         INTEGER NOT NULL REFERENCES categories(category_id),
    source_transaction_id INTEGER REFERENCES transactions(transaction_id),
    label_origin        TEXT NOT NULL DEFAULT 'imported'
                        CHECK (label_origin IN ('imported', 'manual')),
    original_category_id INTEGER REFERENCES categories(category_id),
    reviewed_at         TEXT,
    UNIQUE (training_import_id, source_row_number)
);

CREATE INDEX training_examples_exact_lookup_idx
    ON training_examples(transaction_date, amount_pence, account_name_key, description_key);
CREATE INDEX training_examples_category_idx
    ON training_examples(category_id);
CREATE UNIQUE INDEX training_examples_source_transaction_idx
    ON training_examples(source_transaction_id)
    WHERE source_transaction_id IS NOT NULL;

CREATE INDEX training_examples_manual_idx
    ON training_examples(label_origin)
    WHERE label_origin = 'manual';

CREATE TABLE error_review_decisions (
    decision_id INTEGER PRIMARY KEY,
    example_id INTEGER NOT NULL REFERENCES training_examples(example_id),
    previous_category_id INTEGER NOT NULL REFERENCES categories(category_id),
    chosen_category_id INTEGER NOT NULL REFERENCES categories(category_id),
    previous_label_origin TEXT NOT NULL,
    previous_original_category_id INTEGER REFERENCES categories(category_id),
    previous_reviewed_at TEXT,
    source_transaction_id INTEGER REFERENCES transactions(transaction_id),
    previous_transaction_category_id INTEGER REFERENCES categories(category_id),
    previous_transaction_category_source TEXT,
    previous_transaction_review_required INTEGER,
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    undone_at TEXT
);
CREATE INDEX error_review_decisions_recent_idx ON error_review_decisions(decided_at DESC);
CREATE INDEX error_review_decisions_example_idx ON error_review_decisions(example_id, decision_id DESC);

CREATE TABLE enable_banking_accounts (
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
CREATE INDEX enable_banking_accounts_account_id_idx
    ON enable_banking_accounts(account_id);

CREATE TABLE enable_banking_entry_refs (
    account_key     TEXT NOT NULL,
    entry_reference TEXT NOT NULL,
    transaction_id  INTEGER NOT NULL REFERENCES transactions(transaction_id) ON DELETE CASCADE,
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (account_key, entry_reference)
);
CREATE INDEX enable_banking_entry_refs_tx_idx
    ON enable_banking_entry_refs(transaction_id);

CREATE TABLE sync_runs (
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
CREATE INDEX sync_runs_started_at_idx
    ON sync_runs(started_at DESC);

CREATE TABLE sync_alerts (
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

CREATE TABLE spending_alert_settings (
    id                       INTEGER PRIMARY KEY CHECK (id = 1),
    enabled                  INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    weekly_target_pence      INTEGER CHECK (weekly_target_pence IS NULL OR weekly_target_pence > 0),
    excluded_categories_json TEXT NOT NULL DEFAULT '["Rent"]',
    use_apple_model          INTEGER NOT NULL DEFAULT 1 CHECK (use_apple_model IN (0, 1)),
    updated_at               TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO spending_alert_settings (id, enabled, weekly_target_pence, excluded_categories_json, use_apple_model)
VALUES (1, 1, NULL, '["Rent"]', 1);

CREATE TABLE spending_alert_history (
    alert_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    iso_week     TEXT NOT NULL,
    signal_type  TEXT NOT NULL,
    severity     REAL NOT NULL,
    title        TEXT NOT NULL,
    body         TEXT NOT NULL,
    narrator     TEXT NOT NULL,
    facts_json   TEXT NOT NULL,
    sent_at      TEXT NOT NULL
);

CREATE INDEX spending_alert_history_week_idx
    ON spending_alert_history(iso_week, sent_at DESC);

INSERT INTO categories (name, kind) VALUES
    ('Uncategorised', 'spending'),
    ('Groceries', 'spending'),
    ('Utilities', 'spending'),
    ('Rent', 'spending'),
    ('Transport', 'spending'),
    ('Education', 'spending'),
    ('Going out', 'spending'),
    ('Retail', 'spending'),
    ('Activities', 'spending'),
    ('Medical', 'spending'),
    ('Holiday', 'spending'),
    ('Miscellaneous', 'spending'),
    ('Income', 'income'),
    ('Transfer', 'transfer');
