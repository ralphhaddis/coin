-- Migration 012: Smart weekly and monthly spending alert settings and history.

CREATE TABLE IF NOT EXISTS spending_alert_settings (
    id                       INTEGER PRIMARY KEY CHECK (id = 1),
    enabled                  INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    weekly_target_pence      INTEGER CHECK (weekly_target_pence IS NULL OR weekly_target_pence > 0),
    excluded_categories_json TEXT NOT NULL DEFAULT '["Rent"]',
    use_apple_model          INTEGER NOT NULL DEFAULT 1 CHECK (use_apple_model IN (0, 1)),
    updated_at               TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT OR IGNORE INTO spending_alert_settings (id, enabled, weekly_target_pence, excluded_categories_json, use_apple_model)
VALUES (1, 1, NULL, '["Rent"]', 1);

CREATE TABLE IF NOT EXISTS spending_alert_history (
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

CREATE INDEX IF NOT EXISTS spending_alert_history_week_idx
    ON spending_alert_history(iso_week, sent_at DESC);
