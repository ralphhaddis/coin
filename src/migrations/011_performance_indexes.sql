-- Partial and composite indexes for review queue, spending dashboard, and manual training lookups.

CREATE INDEX IF NOT EXISTS transactions_review_pending_idx
    ON transactions(transaction_date DESC, transaction_id DESC)
    WHERE review_required = 1 OR category_id IS NULL;

CREATE INDEX IF NOT EXISTS transactions_confirmed_spend_idx
    ON transactions(category_id, transaction_date DESC)
    WHERE review_required = 0 AND amount_pence < 0;

CREATE INDEX IF NOT EXISTS training_examples_manual_idx
    ON training_examples(label_origin)
    WHERE label_origin = 'manual';
