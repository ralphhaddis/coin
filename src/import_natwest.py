#!/usr/bin/env python3
"""Preview and import NatWest CSV transaction exports into Coin's SQLite DB."""

from __future__ import annotations

import argparse
import csv
import hashlib
import sqlite3
import sys
import unicodedata
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path

from description_cleaner import clean_description


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE = PROJECT_ROOT / "data" / "coin.sqlite"
REQUIRED_COLUMNS = {
    "Date",
    "Type",
    "Description",
    "Value",
    "Balance",
    "Account Name",
    "Account Number",
}


@dataclass(frozen=True)
class Transaction:
    source_row_number: int
    transaction_date: str
    transaction_type: str
    description: str
    amount_pence: int
    balance_pence: int | None
    account_name: str
    account_number: str


def canonical_uk_account_number(raw: str | None) -> str | None:
    """Extract the canonical 8-digit UK account number from CSV, BBAN, or IBAN formats."""
    if not raw:
        return None
    cleaned = re.sub(r"[\s'\-\u2010-\u2015]+", "", str(raw)).upper()
    if cleaned.startswith("EB:"):
        return None
    # UK IBAN: GB + 2 check digits + 4 bank letters + 6 sort code digits + 8 account digits
    if re.fullmatch(r"GB\d{2}[A-Z]{4}\d{14}", cleaned):
        return cleaned[-8:]
    # Pure digits: 8-digit account number or 14-digit sortcode+account (BBAN)
    if cleaned.isdigit():
        if len(cleaned) == 8:
            return cleaned
        if len(cleaned) == 14:
            return cleaned[-8:]
    return None


def cross_source_merchant_score(left_raw: str, right_raw: str) -> float:
    """Score similarity between cleaned merchant descriptions across CSV and Open Banking."""
    left = normalise(clean_description(left_raw) or left_raw)
    right = normalise(clean_description(right_raw) or right_raw)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    if len(shorter) >= 4 and shorter in longer:
        return max(0.85, SequenceMatcher(None, left, right, autojunk=False).ratio())
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _parse_iso_date_safe(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def pounds_to_pence(value: str | None, *, field: str, row_number: int) -> int:
    try:
        amount = Decimal((value or "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"Row {row_number}: invalid {field} amount {value!r}") from exc
    if not amount.is_finite() or amount.as_tuple().exponent < -2:
        raise ValueError(f"Row {row_number}: {field} must be a finite amount with at most 2 decimal places")
    return int(amount * 100)


def parse_csv(path: Path) -> tuple[list[Transaction], str]:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)

    transactions: list[Transaction] = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            if reader.fieldnames is None:
                raise ValueError("The file is empty or has no CSV header")
            columns = {column.strip() for column in reader.fieldnames}
            missing = REQUIRED_COLUMNS - columns
            if missing:
                raise ValueError("Missing required CSV columns: " + ", ".join(sorted(missing)))

            for row_number, row in enumerate(reader, start=2):
                if None in row:
                    raise ValueError(f"Row {row_number}: more values than the CSV header")
                if not any((value or "").strip() for value in row.values()):
                    continue
                # Use stripped header names, so harmless whitespace around a header is accepted.
                clean_row = {(key or "").strip(): value for key, value in row.items()}
                try:
                    parsed_date = datetime.strptime(clean_row["Date"].strip(), "%d %b %Y").date()
                except (ValueError, AttributeError) as exc:
                    raise ValueError(f"Row {row_number}: invalid date {clean_row.get('Date')!r}; expected e.g. '21 Sep 2026'") from exc

                account_name = (clean_row.get("Account Name") or "").strip()
                account_number = (clean_row.get("Account Number") or "").strip()
                description = (clean_row.get("Description") or "").strip()
                transaction_type = (clean_row.get("Type") or "").strip()
                missing_fields = [
                    label for label, value in (
                        ("Account Name", account_name),
                        ("Account Number", account_number),
                        ("Description", description),
                    ) if not value
                ]
                if missing_fields:
                    raise ValueError(
                        f"Row {row_number}: required field(s) blank: " + ", ".join(missing_fields)
                    )
                # NatWest sometimes emits reversal/duplicate ledger rows without a Type.
                # Keep the financial row and mark the missing metadata explicitly; never
                # guess a transaction type from its description.
                if not transaction_type:
                    transaction_type = "Unspecified"

                transactions.append(
                    Transaction(
                        source_row_number=row_number,
                        transaction_date=parsed_date.isoformat(),
                        transaction_type=transaction_type,
                        description=description,
                        amount_pence=pounds_to_pence(clean_row["Value"], field="Value", row_number=row_number),
                        balance_pence=pounds_to_pence(clean_row["Balance"], field="Balance", row_number=row_number),
                        account_name=account_name,
                        account_number=account_number,
                    )
                )
    except UnicodeDecodeError as exc:
        raise ValueError("Could not read this file as UTF-8 CSV") from exc

    if not transactions:
        raise ValueError("No transaction rows found")
    return transactions, digest.hexdigest()


def money(pence: int | None) -> str:
    return f"£{(pence or 0) / 100:,.2f}"


def masked_account(number: str) -> str:
    return f"…{number[-4:]}" if len(number) >= 4 else "…"


def normalise(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def build_merchant_training_lookup(connection: sqlite3.Connection) -> dict[str, int]:
    """Build high-purity merchant labels from the training period only."""
    available = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'training_examples'"
    ).fetchone()
    if not available:
        return {}
    rows = connection.execute(
        """SELECT transaction_date, amount_pence, account_name_key, description_key,
                  label_origin, description, category_id
           FROM training_examples
           WHERE TRIM(description)<>'' AND TRIM(source_category)<>''"""
    ).fetchall()
    manual_keys = {
        (row[0], row[1], row[2], row[3])
        for row in rows
        if row[4] == "manual" and row[0] and row[1] is not None and row[2]
    }
    counts: dict[str, Counter[int]] = defaultdict(Counter)
    for row in rows:
        key = (row[0], row[1], row[2], row[3])
        if row[4] != "manual" and row[0] and row[1] is not None and row[2] and key in manual_keys:
            continue
        merchant = clean_description(row[5])
        if merchant:
            counts[merchant][row[6]] += 1

    matches: dict[str, int] = {}
    for merchant, category_counts in counts.items():
        category_id, support = category_counts.most_common(1)[0]
        total = sum(category_counts.values())
        if total >= 2 and support / total >= 0.95:
            matches[merchant] = category_id
    return matches


def apply_merchant_training_matches(connection: sqlite3.Connection) -> int:
    """Resolve pending rows whose cleaned merchant has a high-agreement reviewed label."""
    merchant_lookup = build_merchant_training_lookup(connection)
    if not merchant_lookup:
        return 0
    rows = connection.execute(
        """SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,a.account_name
           FROM transactions t JOIN accounts a USING(account_id)
           WHERE (review_required=1 OR category_id IS NULL)
             AND t.category_source IN ('unreviewed','model','training_lookup')"""
    ).fetchall()
    resolved = []
    for row in rows:
        transaction = Transaction(
            1, row["transaction_date"], "", row["raw_description"],
            row["amount_pence"], 0, row["account_name"], "",
        )
        category_id, match_state = training_lookup(connection, transaction, merchant_lookup)
        if match_state == "merchant_hit":
            resolved.append((category_id, row["transaction_id"]))
    if not resolved:
        return 0
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.executemany(
            """UPDATE transactions SET category_id=?,category_source='training_lookup',
                   review_required=0,classification_confidence=NULL,classification_model=NULL
               WHERE transaction_id=?""",
            resolved,
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return len(resolved)


AUTO_APPROVE_CONFIDENCE = 0.90


def apply_high_confidence_model_matches(
    connection: sqlite3.Connection,
    threshold: float = AUTO_APPROVE_CONFIDENCE,
) -> int:
    """Auto-approve pending model-categorised rows at or above the confidence threshold."""
    cursor = connection.execute(
        """UPDATE transactions
           SET review_required = 0
           WHERE review_required = 1
             AND category_source = 'model'
             AND category_id IS NOT NULL
             AND classification_confidence IS NOT NULL
             AND classification_confidence >= ?""",
        (threshold,),
    )
    connection.commit()
    return int(cursor.rowcount or 0)


def training_lookup(
    connection: sqlite3.Connection,
    transaction: Transaction,
    merchant_lookup: dict[str, int] | None = None,
) -> tuple[int | None, str]:
    """Return category ID and state: hit, miss, ambiguous, or unavailable."""
    available = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'training_examples'"
    ).fetchone()
    if not available:
        return None, "unavailable"
    rows = connection.execute(
        """SELECT DISTINCT category_id, label_origin = 'manual' AS manually_confirmed
           FROM training_examples
           WHERE transaction_date = ? AND amount_pence = ?
             AND account_name_key = ? AND description_key = ?""",
        (
            transaction.transaction_date,
            transaction.amount_pence,
            normalise(transaction.account_name),
            normalise(transaction.description),
        ),
    ).fetchall()
    confirmed_rows = [row for row in rows if row[1]]
    selected_rows = confirmed_rows if confirmed_rows else rows
    category_ids = {row[0] for row in selected_rows}
    if len(category_ids) == 1:
        return next(iter(category_ids)), "hit"
    if len(category_ids) > 1:
        return None, "ambiguous"
    if merchant_lookup is not None:
        merchant_category = merchant_lookup.get(clean_description(transaction.description))
        if merchant_category is not None:
            return merchant_category, "merchant_hit"
    return None, "miss"


def remove_already_imported_rows(
    connection: sqlite3.Connection, transactions: list[Transaction]
) -> tuple[list[Transaction], int]:
    """Filter row-for-row overlap using exact CSV fields plus fuzzy matching against Open Banking rows."""
    existing: dict[tuple[str, str, str, str, int, int], int] = {}
    rows = connection.execute(
        """SELECT a.account_number,t.transaction_date,t.transaction_type,t.raw_description,
                  t.amount_pence,t.balance_pence,COUNT(*)
           FROM transactions t JOIN accounts a USING(account_id)
           GROUP BY a.account_number,t.transaction_date,t.transaction_type,t.raw_description,
                    t.amount_pence,t.balance_pence"""
    ).fetchall()
    for row in rows:
        existing[(row[0], row[1], row[2], normalise(row[3]), row[4], row[5] or 0)] = row[6]

    seen: Counter[tuple[str, str, str, str, int, int]] = Counter()
    after_exact: list[Transaction] = []
    skipped = 0
    for transaction in transactions:
        key = (
            transaction.account_number,
            transaction.transaction_date,
            transaction.transaction_type,
            normalise(transaction.description),
            transaction.amount_pence,
            transaction.balance_pence or 0,
        )
        seen[key] += 1
        if transaction.balance_pence is not None and seen[key] <= existing.get(key, 0):
            skipped += 1
        else:
            after_exact.append(transaction)

    if not after_exact:
        return after_exact, skipped

    # Secondary pass: match incoming CSV rows against existing Open Banking rows (balance_pence IS NULL)
    eb_rows = connection.execute(
        """SELECT t.transaction_id, a.account_number, t.transaction_date, t.raw_description, t.amount_pence
           FROM transactions t JOIN accounts a USING(account_id)
           WHERE t.balance_pence IS NULL"""
    ).fetchall()
    if not eb_rows:
        return after_exact, skipped

    eb_by_bucket: dict[tuple[str, int], list[tuple[int, date, str]]] = defaultdict(list)
    for tx_id, acct_num, tx_date, raw_desc, amt_pence in eb_rows:
        parsed_dt = _parse_iso_date_safe(tx_date)
        if parsed_dt is None:
            continue
        bucket_acct = canonical_uk_account_number(acct_num) or acct_num
        eb_by_bucket[(bucket_acct, int(amt_pence))].append((int(tx_id), parsed_dt, str(raw_desc)))

    # 1-to-1 greedy best-score match so two identical same-day coffees don't collapse.
    candidate_pairs: list[tuple[float, int, int]] = []
    tx_indices_by_pos = list(range(len(after_exact)))
    for idx in tx_indices_by_pos:
        tx = after_exact[idx]
        tx_dt = _parse_iso_date_safe(tx.transaction_date)
        if tx_dt is None:
            continue
        bucket_acct = canonical_uk_account_number(tx.account_number) or tx.account_number
        for eb_tx_id, eb_dt, eb_desc in eb_by_bucket.get((bucket_acct, tx.amount_pence), ()):
            day_diff = abs((tx_dt - eb_dt).days)
            if day_diff > 2:
                continue
            sim = cross_source_merchant_score(tx.description, eb_desc)
            if sim < 0.75:
                continue
            # Prefer exact date matches, then higher merchant similarity.
            score = sim + (0.20 if day_diff == 0 else (0.05 if day_diff == 1 else 0.0))
            candidate_pairs.append((score, idx, eb_tx_id))

    candidate_pairs.sort(key=lambda item: item[0], reverse=True)
    matched_csv: set[int] = set()
    matched_eb: set[int] = set()
    for _score, csv_idx, eb_tx_id in candidate_pairs:
        if csv_idx in matched_csv or eb_tx_id in matched_eb:
            continue
        matched_csv.add(csv_idx)
        matched_eb.add(eb_tx_id)

    retained = [tx for idx, tx in enumerate(after_exact) if idx not in matched_csv]
    skipped += len(matched_csv)
    return retained, skipped


TRANSFER_CUES = (
    "transfer",
    "faster payment",
    "own account",
    "internal transfer",
    "bank transfer",
    "via mobile",
    "online banking",
    "mobile banking",
    "to a/c",
    "from a/c",
)
TRANSFER_TYPE_CODES = {"tfr", "fpo", "fpi", "fps", "dpc"}
PAIRABLE_TYPE_CODES = TRANSFER_TYPE_CODES | {"dbit", "crdt"}
_CARD_PURCHASE_RE = re.compile(r"^\s*\d{3,6}\s+\d{1,2}[A-Z]{3}\d{2}\b", flags=re.IGNORECASE)


def _is_card_purchase(description: str) -> bool:
    return bool(_CARD_PURCHASE_RE.match(description or ""))


def looks_like_bank_transfer(description: str, transaction_type: str) -> bool:
    text = normalise(f"{description} {transaction_type}")
    tokens = set(re.findall(r"[a-z0-9]+", text))
    return bool(tokens & TRANSFER_TYPE_CODES) or any(cue in text for cue in TRANSFER_CUES)


def references_own_account(
    description: str,
    source_account_number: str,
    known_accounts: Sequence[tuple[str, str]],
) -> bool:
    """Return True if description unambiguously references another local account (e.g. Saver)."""
    if not description or _is_card_purchase(description):
        return False
    source_canon = canonical_uk_account_number(source_account_number) or source_account_number
    desc_norm = normalise(description)
    # Strip spaces/hyphens inside sort-code/account pairs while preserving word boundaries elsewhere.
    desc_compact_digits = re.sub(r"(?<=\d)[\s\-']+(?=\d)", "", desc_norm)
    has_cue = any(cue in desc_norm for cue in TRANSFER_CUES)

    for acct_num, acct_name in known_accounts:
        other_canon = canonical_uk_account_number(acct_num) or acct_num
        if other_canon == source_canon:
            continue
        # 1. Exact canonical 8-digit account number match (e.g. 12345678 or 000000-12345678)
        if other_canon.isdigit() and len(other_canon) == 8:
            if re.search(rf"(?<!\d){re.escape(other_canon)}(?!\d)", desc_compact_digits):
                return True
        # 2. Standalone account name match (length >= 4) paired with to/from or transfer/mobile cue
        name_norm = normalise(acct_name or "")
        if len(name_norm) >= 4:
            escaped = re.escape(name_norm)
            if re.search(rf"\b(?:to|from)\s+{escaped}\b", desc_norm):
                return True
            if has_cue and re.search(rf"\b{escaped}\b", desc_norm):
                return True
    return False


def detect_internal_transfer_pairs(
    connection: sqlite3.Connection, transactions: list[Transaction]
) -> tuple[set[int], set[int]]:
    """Find single-sided own-account transfers and unique opposite-value cross-account pairs.

    Pass 1 catches transfers referencing another local account (such as an unsynced Saver).
    Pass 2 pairs opposite-value entries on different canonical accounts (supporting Open Banking
    DBIT/CRDT entries and ±1 day posting lag when at least one side has an explicit transfer cue).
    Returns incoming transaction row numbers and existing transaction IDs.
    """
    if not transactions:
        return set(), set()

    known_accounts = [
        (str(r[0]), str(r[1]))
        for r in connection.execute("SELECT account_number, account_name FROM accounts").fetchall()
    ]

    incoming_rows: set[int] = set()
    existing_ids: set[int] = set()
    candidates: dict[tuple[str, int], dict[str, object]] = {}

    for transaction in transactions:
        if transaction.amount_pence == 0:
            continue
        own_ref = references_own_account(transaction.description, transaction.account_number, known_accounts)
        if own_ref:
            incoming_rows.add(transaction.source_row_number)
        explicit = own_ref or looks_like_bank_transfer(transaction.description, transaction.transaction_type)
        pairable_type = transaction.transaction_type.strip().casefold() in PAIRABLE_TYPE_CODES
        if not explicit and (not pairable_type or _is_card_purchase(transaction.description)):
            continue
        parsed_dt = _parse_iso_date_safe(transaction.transaction_date)
        if parsed_dt is None:
            continue
        canon_acct = canonical_uk_account_number(transaction.account_number) or transaction.account_number
        candidates[("new", transaction.source_row_number)] = {
            "account": canon_acct,
            "date": parsed_dt,
            "amount": transaction.amount_pence,
            "explicit": explicit,
        }

    if not candidates:
        return incoming_rows, existing_ids

    min_date = min(item["date"] for item in candidates.values()) - timedelta(days=1)
    max_date = max(item["date"] for item in candidates.values()) + timedelta(days=1)
    existing_rows = connection.execute(
        """SELECT t.transaction_id, a.account_number, t.transaction_date, t.amount_pence,
                  t.raw_description, t.transaction_type, t.category_source, c.kind
           FROM transactions t JOIN accounts a USING(account_id)
           LEFT JOIN categories c USING(category_id)
           WHERE t.transaction_date BETWEEN ? AND ? AND t.amount_pence<>0
             AND t.category_source IN ('unreviewed','model','training_lookup')
             AND COALESCE(c.kind,'')<>'transfer'""",
        (min_date.isoformat(), max_date.isoformat()),
    ).fetchall()
    for row in existing_rows:
        own_ref = references_own_account(row[4], row[1], known_accounts)
        explicit = own_ref or looks_like_bank_transfer(row[4], row[5])
        pairable_type = str(row[5] or "").strip().casefold() in PAIRABLE_TYPE_CODES
        if not explicit and (not pairable_type or _is_card_purchase(row[4])):
            continue
        parsed_dt = _parse_iso_date_safe(row[2])
        if parsed_dt is None:
            continue
        canon_acct = canonical_uk_account_number(row[1]) or row[1]
        candidates[("old", int(row[0]))] = {
            "account": canon_acct,
            "date": parsed_dt,
            "amount": int(row[3]),
            "explicit": explicit,
        }

    adjacency: dict[tuple[str, int], set[tuple[str, int]]] = {key: set() for key in candidates}
    keys = list(candidates)
    for index, left_key in enumerate(keys):
        left = candidates[left_key]
        for right_key in keys[index + 1:]:
            right = candidates[right_key]
            if left_key[0] == right_key[0] == "old":
                continue
            if left["account"] == right["account"] or left["amount"] != -right["amount"]:
                continue
            day_diff = abs((left["date"] - right["date"]).days)
            if day_diff == 0 or (day_diff == 1 and (left["explicit"] or right["explicit"])):
                adjacency[left_key].add(right_key)
                adjacency[right_key].add(left_key)

    for key, matches in adjacency.items():
        if len(matches) != 1:
            continue
        other = next(iter(matches))
        if len(adjacency[other]) != 1:
            continue
        if key[0] == "new":
            incoming_rows.add(key[1])
        else:
            existing_ids.add(key[1])
    return incoming_rows, existing_ids


def show_preview(path: Path, transactions: list[Transaction], digest: str, database: Path) -> bool:
    print(f"File: {path.name}")
    print(f"Rows: {len(transactions)}")
    print(f"Date range: {min(t.transaction_date for t in transactions)} to {max(t.transaction_date for t in transactions)}")
    print(f"SHA-256: {digest}")

    by_account: dict[tuple[str, str], list[Transaction]] = defaultdict(list)
    for transaction in transactions:
        by_account[(transaction.account_name, transaction.account_number)].append(transaction)
    print("Accounts:")
    for (name, number), rows in sorted(by_account.items()):
        net = sum(row.amount_pence for row in rows)
        print(f"  {name} ({masked_account(number)}): {len(rows)} rows, net {money(net)}")

    types = Counter(t.transaction_type for t in transactions)
    print("Transaction types: " + ", ".join(f"{name}={count}" for name, count in sorted(types.items())))
    if types["Unspecified"]:
        print(f"Note: {types['Unspecified']} row(s) had a blank Type; retained with Type set to 'Unspecified'.")
    print("Sample rows:")
    for t in transactions[:5]:
        print(f"  {t.transaction_date} | {money(t.amount_pence)} | {t.account_name} | {t.description}")

    if database.exists():
        with sqlite3.connect(database) as connection:
            duplicate = connection.execute(
                "SELECT import_id FROM imports WHERE file_sha256 = ?", (digest,)
            ).fetchone()
            if not duplicate:
                merchant_lookup = build_merchant_training_lookup(connection)
                results = Counter(training_lookup(connection, transaction, merchant_lookup)[1] for transaction in transactions)
                if results["unavailable"] == len(transactions):
                    print("Training lookup: not set up yet")
                else:
                    print(
                        f"Exact training matches: {results['hit']}; consistent merchant matches: {results['merchant_hit']}; "
                        f"conflicting exact matches: {results['ambiguous']}"
                    )
        if duplicate:
            print(f"\nThis exact file was already imported (import ID {duplicate[0]}). No changes made.")
            return True
    return False


def commit_import(
    path: Path,
    database: Path,
    transactions: list[Transaction],
    digest: str,
    suggestions: dict[int, tuple[int, float]] | None = None,
    model_name: str | None = None,
    transfer_rows: set[int] | None = None,
    transfer_existing_ids: set[int] | None = None,
    *,
    preserve_existing_account_names: bool = False,
    on_transaction_inserted: Callable[[sqlite3.Connection, Transaction, int], None] | None = None,
) -> int:
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database, timeout=15)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        connection.execute("BEGIN IMMEDIATE")
        if transfer_rows is None or transfer_existing_ids is None:
            detected_rows, detected_existing = detect_internal_transfer_pairs(connection, transactions)
            transfer_rows = detected_rows if transfer_rows is None else transfer_rows
            transfer_existing_ids = detected_existing if transfer_existing_ids is None else transfer_existing_ids
        else:
            transfer_rows = set(transfer_rows)
            transfer_existing_ids = set(transfer_existing_ids)

        transfer_category = None
        if transfer_rows or transfer_existing_ids:
            transfer_category = connection.execute(
                "SELECT category_id FROM categories WHERE name='Transfer' AND kind='transfer'"
            ).fetchone()
            if transfer_category is None:
                raise ValueError("Automatic transfer detection needs a 'Transfer' category with kind='transfer'")
            transfer_category_id = transfer_category[0]
            if transfer_existing_ids:
                connection.executemany(
                    """UPDATE transactions SET category_id=?,category_source='rule',review_required=0,
                              classification_confidence=NULL,classification_model=NULL
                       WHERE transaction_id=? AND category_source IN ('unreviewed','model','training_lookup')""",
                    [(transfer_category_id, transaction_id) for transaction_id in sorted(transfer_existing_ids)],
                )
        existing = connection.execute(
            "SELECT import_id FROM imports WHERE file_sha256 = ?", (digest,)
        ).fetchone()
        if existing:
            raise ValueError(f"This exact file was already imported as import ID {existing[0]}")

        cursor = connection.execute(
            "INSERT INTO imports (filename, file_sha256, row_count) VALUES (?, ?, ?)",
            (path.name, digest, len(transactions)),
        )
        import_id = cursor.lastrowid
        merchant_lookup = build_merchant_training_lookup(connection)

        account_ids: dict[str, int] = {}
        for transaction in transactions:
            number = transaction.account_number
            if number not in account_ids:
                if preserve_existing_account_names:
                    connection.execute(
                        "INSERT OR IGNORE INTO accounts (account_number, account_name) VALUES (?, ?)",
                        (number, transaction.account_name),
                    )
                else:
                    connection.execute(
                        "INSERT INTO accounts (account_number, account_name) VALUES (?, ?) "
                        "ON CONFLICT(account_number) DO UPDATE SET account_name = excluded.account_name",
                        (number, transaction.account_name),
                    )
                account_ids[number] = connection.execute(
                    "SELECT account_id FROM accounts WHERE account_number = ?", (number,)
                ).fetchone()[0]

            category_id, match_state = training_lookup(connection, transaction, merchant_lookup)
            has_training_match = match_state in ("hit", "merchant_hit")
            is_transfer = transaction.source_row_number in transfer_rows
            suggestion = suggestions.get(transaction.source_row_number) if suggestions else None
            auto_approved_model = (
                not is_transfer
                and not has_training_match
                and suggestion is not None
                and suggestion[1] >= AUTO_APPROVE_CONFIDENCE
            )
            tx_cursor = connection.execute(
                """INSERT INTO transactions (
                       account_id, import_id, source_row_number, transaction_date,
                       transaction_type, raw_description, amount_pence, balance_pence,
                       category_id, category_source, review_required,
                       classification_confidence, classification_model
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    account_ids[number],
                    import_id,
                    transaction.source_row_number,
                    transaction.transaction_date,
                    transaction.transaction_type,
                    transaction.description,
                    transaction.amount_pence,
                    transaction.balance_pence,
                    transfer_category_id if is_transfer else category_id if has_training_match else (
                        suggestion[0] if suggestion is not None else None
                    ),
                    "rule" if is_transfer else "training_lookup" if has_training_match else (
                        "model" if suggestion is not None else "unreviewed"
                    ),
                    0 if is_transfer or has_training_match or auto_approved_model else 1,
                    None if is_transfer or has_training_match or suggestion is None
                    else suggestion[1],
                    None if is_transfer or has_training_match or suggestion is None
                    else model_name,
                ),
            )
            if on_transaction_inserted is not None:
                on_transaction_inserted(connection, transaction, int(tx_cursor.lastrowid))
        connection.commit()
        return import_id
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path, help="NatWest CSV file to preview or import")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE, help=f"SQLite database (default: {DEFAULT_DATABASE})")
    parser.add_argument("--commit", action="store_true", help="Import after showing the preview and receiving confirmation")
    args = parser.parse_args()

    path = args.csv_file.expanduser().resolve()
    database = args.database.expanduser().resolve()
    if not path.is_file():
        print(f"Error: CSV file not found: {path}", file=sys.stderr)
        return 2

    try:
        transactions, digest = parse_csv(path)
        already_imported = show_preview(path, transactions, digest, database)
        if already_imported or not args.commit:
            if not args.commit and not already_imported:
                print("\nPreview only. Re-run with --commit to import these rows.")
            return 0

        answer = input("\nType IMPORT to save these rows to SQLite: ").strip()
        if answer != "IMPORT":
            print("Import cancelled; database unchanged.")
            return 0

        import_id = commit_import(path, database, transactions, digest)
        print(f"Imported {len(transactions)} transactions (import ID {import_id}).")
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
