#!/usr/bin/env python3
"""Shared provider-agnostic infrastructure for automated bank sync."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import urllib.error
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from classifier_service import (
    MODEL_NAME,
    TrainingDataUnavailableError,
    predict_many,
    train_from_database,
)
from import_natwest import (
    Transaction,
    commit_import,
    cross_source_merchant_score,
    detect_internal_transfer_pairs,
)


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE = ROOT / "data" / "coin.sqlite"


class BankSyncError(RuntimeError):
    def __init__(self, message: str, *, code: str = "error", retry_after_seconds: int | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds


@dataclass
class SyncReport:
    status: str = "ok"
    accounts_attempted: int = 0
    accounts_succeeded: int = 0
    transactions_imported: int = 0
    duplicates_skipped: int = 0
    non_gbp_skipped: int = 0
    malformed_rows_skipped: int = 0
    coverage_gaps: list[dict[str, str]] = field(default_factory=list)
    would_import: list[dict[str, object]] = field(default_factory=list)
    matched_existing: list[dict[str, object]] = field(default_factory=list)
    error_code: str | None = None
    error_summary: str | None = None
    dry_run: bool = False


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def utc_now_stamp(now: datetime | None = None) -> str:
    return (now or utc_now()).strftime("%Y%m%d-%H%M%S-%f")


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def redact_secrets(text: str, limit: int = 500) -> str:
    """Strip embedded URL credentials, auth headers, and PEM blocks before logging or displaying."""
    cleaned = re.sub(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        "[REDACTED KEY]",
        str(text or ""),
        flags=re.DOTALL,
    )
    cleaned = re.sub(r"https?://[^@\s/]+@", "https://[REDACTED]@", cleaned)
    cleaned = re.sub(r"Basic\s+[A-Za-z0-9+/=]+", "Basic [REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"Bearer\s+[A-Za-z0-9\-._~+/=]+", "Bearer [REDACTED]", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()[:limit]


def provider_pounds_to_pence(value: object, *, error_cls: type[BankSyncError] = BankSyncError) -> int:
    """Convert a provider GBP amount string/number into exact integer pence."""
    cleaned = str(value).strip().replace(",", "")
    if not cleaned:
        raise error_cls(f"Provider returned an empty transaction amount: {value!r}", code="error")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise error_cls(f"Provider returned an invalid transaction amount: {value!r}", code="error") from exc
    if not amount.is_finite():
        raise error_cls(f"Provider returned a non-finite transaction amount: {value!r}", code="error")
    quantized = amount.quantize(Decimal("0.01"))
    if amount != quantized:
        raise error_cls(f"Provider returned an invalid GBP precision: {value!r}", code="error")
    return int(quantized * 100)


def validate_private_file(path: Path, label: str, *, error_cls: type[BankSyncError] = BankSyncError) -> Path:
    resolved = path.expanduser()
    try:
        st = os.lstat(resolved)
    except FileNotFoundError as exc:
        raise error_cls(f"{label} not found: {resolved}", code="config_error") from exc
    if stat.S_ISLNK(st.st_mode):
        raise error_cls(f"{label} must not be a symlink: {resolved}", code="config_error")
    if not stat.S_ISREG(st.st_mode):
        raise error_cls(f"{label} must be a regular file: {resolved}", code="config_error")
    if os.name == "posix":
        if st.st_uid != os.getuid():
            raise error_cls(f"{label} must be owned by the current user: {resolved}", code="config_error")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise error_cls(
                f"{label} is accessible to other local users. Restrict it with: chmod 600 {resolved}",
                code="config_error",
            )
    return resolved.resolve()


def keychain_get(service: str, account: str) -> str | None:
    security_bin = "/usr/bin/security"
    if not os.path.isfile(security_bin):
        return None
    try:
        result = subprocess.run(
            [security_bin, "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def atomic_write_json(path: Path, payload: dict[str, object], *, prefix: str = ".bank-sync-", mode: int = 0o600) -> None:
    """Atomically write JSON with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        if os.name == "posix":
            os.chmod(path, mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if raw.isdigit():
        return max(1, min(int(raw), 7 * 86_400))
    return None


def is_dns_or_network_error(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, socket.gaierror, socket.timeout, ConnectionError, urllib.error.URLError))


def ensure_sync_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS enable_banking_accounts (
            account_uid TEXT PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts(account_id),
            identification_hash TEXT,
            canonical_number TEXT,
            display_name TEXT,
            last_booked_date TEXT,
            last_success_at TEXT,
            last_error_code TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            retry_after_utc TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS enable_banking_entry_refs (
            account_key TEXT NOT NULL,
            entry_reference TEXT NOT NULL,
            transaction_id INTEGER NOT NULL REFERENCES transactions(transaction_id) ON DELETE CASCADE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (account_key, entry_reference)
        );
        CREATE TABLE IF NOT EXISTS sync_runs (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            trigger TEXT NOT NULL,
            status TEXT NOT NULL,
            accounts_attempted INTEGER NOT NULL DEFAULT 0,
            accounts_succeeded INTEGER NOT NULL DEFAULT 0,
            transactions_imported INTEGER NOT NULL DEFAULT 0,
            duplicates_skipped INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error_summary TEXT
        );
        CREATE TABLE IF NOT EXISTS sync_alerts (
            alert_key TEXT PRIMARY KEY,
            severity TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            last_notified_at TEXT,
            acknowledged_at TEXT,
            resolved_at TEXT,
            occurrence_count INTEGER NOT NULL DEFAULT 1
        );
        """
    )


@contextmanager
def open_db(database: Path) -> Iterator[sqlite3.Connection]:
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        yield connection
        connection.commit()
    except Exception:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        connection.close()


def require_initialized_db(connection: sqlite3.Connection, *, error_cls: type[BankSyncError] = BankSyncError) -> None:
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone():
        raise error_cls(
            "Database is not initialized (missing accounts table). Run ./.venv/bin/python src/setup.py first.",
            code="config_error",
        )


def send_macos_notification(title: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    clean_title = title[:120]
    clean_message = message[:240]
    coin_bin = Path.home() / "Applications" / "Coin.app" / "Contents" / "MacOS" / "Coin"
    if coin_bin.is_file() and os.access(coin_bin, os.X_OK):
        try:
            proc = subprocess.run(
                [str(coin_bin), "--notify", clean_title, clean_message],
                capture_output=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    osascript_bin = "/usr/bin/osascript"
    if not os.path.isfile(osascript_bin):
        return
    try:
        subprocess.run(
            [
                osascript_bin,
                "-e",
                "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                "--",
                clean_title,
                clean_message,
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def upsert_alert(
    connection: sqlite3.Connection,
    *,
    alert_key: str,
    severity: str,
    title: str,
    message: str,
    now: datetime,
    notify_cooldown_hours: float | None,
    notify_fn: Callable[[str, str], None] = send_macos_notification,
) -> bool:
    now_iso = iso_utc(now)
    row = connection.execute(
        "SELECT last_notified_at, resolved_at, occurrence_count FROM sync_alerts WHERE alert_key = ?",
        (alert_key,),
    ).fetchone()
    should_notify = False
    if row is None or row["resolved_at"] is not None:
        should_notify = True
        connection.execute(
            """INSERT INTO sync_alerts
                   (alert_key, severity, title, message, first_seen_at, last_seen_at,
                    last_notified_at, acknowledged_at, resolved_at, occurrence_count)
               VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 1)
               ON CONFLICT(alert_key) DO UPDATE SET
                   severity=excluded.severity, title=excluded.title, message=excluded.message,
                   first_seen_at=excluded.first_seen_at, last_seen_at=excluded.last_seen_at,
                   acknowledged_at=NULL, resolved_at=NULL, occurrence_count=1""",
            (alert_key, severity, title, message, now_iso, now_iso),
        )
    else:
        connection.execute(
            """UPDATE sync_alerts
               SET severity=?, title=?, message=?, last_seen_at=?, occurrence_count=occurrence_count+1
               WHERE alert_key=?""",
            (severity, title, message, now_iso, alert_key),
        )
        if notify_cooldown_hours is not None:
            last_notified = parse_iso_dt(row["last_notified_at"])
            if last_notified is None or (now - last_notified).total_seconds() >= notify_cooldown_hours * 3600:
                should_notify = True

    if should_notify:
        connection.execute("UPDATE sync_alerts SET last_notified_at=? WHERE alert_key=?", (now_iso, alert_key))
        connection.commit()
        notify_fn(title, message)
    else:
        connection.commit()
    return should_notify


def resolve_alerts(connection: sqlite3.Connection, keys: list[str], now: datetime) -> None:
    if not keys:
        return
    now_iso = iso_utc(now)
    connection.executemany(
        "UPDATE sync_alerts SET resolved_at=? WHERE alert_key=? AND resolved_at IS NULL",
        [(now_iso, key) for key in keys],
    )
    connection.commit()


def record_rate_limit_alert(
    connection: sqlite3.Connection,
    *,
    provider_label: str,
    now_dt: datetime,
    notify_fn: Callable[[str, str], None],
) -> None:
    existing_rl = connection.execute(
        "SELECT first_seen_at FROM sync_alerts WHERE alert_key='rate_limited' AND resolved_at IS NULL"
    ).fetchone()
    if existing_rl:
        first_seen = parse_iso_dt(existing_rl["first_seen_at"])
        if first_seen and (now_dt - first_seen).total_seconds() >= 24 * 3600:
            upsert_alert(
                connection,
                alert_key="rate_limited",
                severity="warn",
                title="Coin: Bank sync rate-limited",
                message=f"{provider_label} has returned HTTP 429 for over 24 hours.",
                now=now_dt,
                notify_cooldown_hours=24,
                notify_fn=notify_fn,
            )
    else:
        now_iso = iso_utc(now_dt)
        connection.execute(
            """INSERT INTO sync_alerts
                   (alert_key, severity, title, message, first_seen_at, last_seen_at, occurrence_count)
               VALUES ('rate_limited', 'info', 'Coin: Sync rate-limited', ?, ?, ?, 1)
               ON CONFLICT(alert_key) DO UPDATE SET
                   last_seen_at=excluded.last_seen_at, resolved_at=NULL,
                   occurrence_count=occurrence_count+1""",
            (f"Waiting for {provider_label} rate-limit cooldown.", now_iso, now_iso),
        )


def record_sync_run(
    database: Path,
    *,
    started_at: str,
    trigger: str,
    report: SyncReport,
    now_fn: Callable[[], datetime] = utc_now,
    error_cls: type[BankSyncError] = BankSyncError,
) -> None:
    if report.dry_run:
        return
    if not database.is_file():
        raise error_cls("Database is not initialized. Run ./.venv/bin/python src/setup.py first.", code="config_error")
    with open_db(database) as connection:
        require_initialized_db(connection, error_cls=error_cls)
        ensure_sync_tables(connection)
        connection.execute(
            """INSERT INTO sync_runs
                   (started_at, finished_at, trigger, status, accounts_attempted,
                    accounts_succeeded, transactions_imported, duplicates_skipped,
                    error_code, error_summary)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                started_at,
                iso_utc(now_fn()),
                trigger,
                report.status,
                report.accounts_attempted,
                report.accounts_succeeded,
                report.transactions_imported,
                report.duplicates_skipped,
                report.error_code,
                redact_secrets(report.error_summary) if report.error_summary else None,
            ),
        )
        connection.commit()


def get_sync_status(database: Path = DEFAULT_DATABASE) -> dict[str, object]:
    """Return structured sync health, recent runs, and active alerts."""
    status: dict[str, object] = {
        "configured": False,
        "valid_until": None,
        "days_until_expiry": None,
        "accounts": [],
        "recent_runs": [],
        "active_alerts": [],
        "last_run": None,
    }
    if not database.is_file():
        return status

    try:
        with open_db(database) as connection:
            has_tables = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_runs'"
            ).fetchone()
            if not has_tables:
                return status
            accounts = connection.execute(
                """SELECT e.account_uid, e.display_name, e.canonical_number, e.last_booked_date,
                          e.last_success_at, e.last_error_code, e.consecutive_failures,
                          e.retry_after_utc, a.account_name, a.account_number
                   FROM enable_banking_accounts e JOIN accounts a USING(account_id)
                   ORDER BY a.account_name"""
            ).fetchall()
            runs = connection.execute(
                """SELECT run_id, started_at, finished_at, trigger, status, accounts_attempted,
                          accounts_succeeded, transactions_imported, duplicates_skipped,
                          error_code, error_summary
                   FROM sync_runs ORDER BY run_id DESC LIMIT 5"""
            ).fetchall()
            alerts = connection.execute(
                """SELECT alert_key, severity, title, message, first_seen_at, last_seen_at,
                          occurrence_count
                   FROM sync_alerts
                   WHERE resolved_at IS NULL AND acknowledged_at IS NULL
                   ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, last_seen_at DESC"""
            ).fetchall()
            status["accounts"] = [dict(row) for row in accounts]
            status["recent_runs"] = [dict(row) for row in runs]
            status["active_alerts"] = [dict(row) for row in alerts]
            status["last_run"] = dict(runs[0]) if runs else None
    except sqlite3.Error:
        pass
    return status


def dismiss_alert(database: Path, alert_key: str, *, error_cls: type[BankSyncError] = BankSyncError) -> None:
    if not database.is_file():
        raise error_cls("Database is not initialized. Run ./.venv/bin/python src/setup.py first.", code="config_error")
    with open_db(database) as connection:
        require_initialized_db(connection, error_cls=error_cls)
        ensure_sync_tables(connection)
        connection.execute(
            "UPDATE sync_alerts SET acknowledged_at=? WHERE alert_key=?",
            (iso_utc(utc_now()), alert_key),
        )
        connection.commit()


def create_db_backup(database: Path, label: str = "sync", keep: int = 10) -> Path:
    """Create a consistent SQLite online backup in data/backups/ and retain the latest `keep` copies."""
    backup_dir = database.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
    stamp = utc_now_stamp()
    safe_label = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-") or "sync"
    dest_path = backup_dir / f"coin.before-{safe_label}-{stamp}.sqlite"
    src = sqlite3.connect(database, timeout=15)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    if os.name == "posix":
        try:
            os.chmod(dest_path, 0o600)
        except OSError:
            pass
    backups = sorted(backup_dir.glob("coin.before-*.sqlite"))
    for stale in backups[:-keep]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
    return dest_path


def maybe_create_weekly_backup(database: Path, *, now: datetime | None = None, keep: int = 7) -> Path | None:
    """Create a rotating weekly SQLite backup in data/backups/ if none exists within the last 7 days."""
    if not database.is_file():
        return None
    backup_dir = database.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
    now_dt = now or utc_now()
    existing = sorted(backup_dir.glob("coin.weekly-*.sqlite"))
    if existing:
        newest_mtime = max(path.stat().st_mtime for path in existing)
        if (now_dt.timestamp() - newest_mtime) < 7 * 86400:
            return None
    dest_path = backup_dir / f"coin.weekly-{utc_now_stamp(now_dt)}.sqlite"
    src = sqlite3.connect(database, timeout=15)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    if os.name == "posix":
        try:
            os.chmod(dest_path, 0o600)
        except OSError:
            pass
    backups = sorted(backup_dir.glob("coin.weekly-*.sqlite"))
    for stale in backups[:-keep]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
    return dest_path


def rollback_import(
    database: Path,
    import_id: int | None = None,
    *,
    force: bool = False,
    error_cls: type[BankSyncError] = BankSyncError,
) -> dict[str, object]:
    """Safely remove a Synci import batch, cascading entry refs and recomputing last_booked_date."""
    if not database.is_file():
        raise error_cls("Database not found.", code="config_error")
    with open_db(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if import_id is None:
            row = connection.execute(
                "SELECT import_id, filename, row_count FROM imports WHERE filename LIKE 'synci-%' ORDER BY import_id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise error_cls("No Synci imports found to roll back.", code="config_error")
        else:
            row = connection.execute(
                "SELECT import_id, filename, row_count FROM imports WHERE import_id = ?",
                (import_id,),
            ).fetchone()
            if row is None:
                raise error_cls(f"Import ID {import_id} not found.", code="config_error")

        target_id = int(row["import_id"])
        filename = str(row["filename"])
        reviewed_count = int(
            connection.execute(
                """SELECT COUNT(*) FROM training_examples te
                   JOIN transactions t ON t.transaction_id = te.source_transaction_id
                   WHERE t.import_id = ?""",
                (target_id,),
            ).fetchone()[0]
        )
        if reviewed_count > 0 and not force:
            raise error_cls(
                f"Import {target_id} has {reviewed_count} manually reviewed transaction(s) linked in training_examples. "
                "Pass --force to detach training references and roll back.",
                code="config_error",
            )
        if reviewed_count > 0:
            connection.execute(
                """UPDATE training_examples SET source_transaction_id = NULL
                   WHERE source_transaction_id IN (SELECT transaction_id FROM transactions WHERE import_id = ?)""",
                (target_id,),
            )

        removed = connection.execute("DELETE FROM transactions WHERE import_id = ?", (target_id,)).rowcount
        connection.execute("DELETE FROM imports WHERE import_id = ?", (target_id,))

        for acct_row in connection.execute(
            "SELECT account_uid, account_id FROM enable_banking_accounts WHERE account_uid LIKE 'synci:%'"
        ).fetchall():
            max_dt = connection.execute(
                """SELECT MAX(t.transaction_date)
                   FROM transactions t
                   JOIN enable_banking_entry_refs r ON r.transaction_id = t.transaction_id
                   WHERE r.account_key = ?""",
                (acct_row["account_uid"],),
            ).fetchone()[0]
            connection.execute(
                "UPDATE enable_banking_accounts SET last_booked_date = ?, updated_at = CURRENT_TIMESTAMP WHERE account_uid = ?",
                (max_dt, acct_row["account_uid"]),
            )
        connection.commit()
    return {"import_id": target_id, "filename": filename, "transactions_removed": int(removed)}


def run_with_sync_lock(
    lock_file: Path,
    fn: Callable[[], SyncReport],
    *,
    error_cls: type[BankSyncError] = BankSyncError,
) -> SyncReport:
    """Run a sync callable while holding an exclusive non-blocking flock."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise error_cls("Another bank sync is already running.", code="locked") from exc
        try:
            return fn()
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def match_existing_csv_rows(
    connection: sqlite3.Connection,
    account_id: int,
    incoming: list[tuple[Transaction, str, str]],
    *,
    exclude_transaction_ids: set[int] | None = None,
) -> tuple[list[tuple[Transaction, str, str]], list[tuple[str, str, int, Transaction]]]:
    """Tier 2 greedy 1-to-1 match against existing transactions on the same account.

    Matches against ALL existing rows on the account except those already claimed by Tier 1
    in this same sync (`exclude_transaction_ids`), so provider ID rotation after 90-day
    re-auth never causes duplicates while keeping distinct same-day identical purchases.
    """
    excluded = exclude_transaction_ids or set()
    existing_rows = [
        row
        for row in connection.execute(
            """SELECT t.transaction_id, t.transaction_date, t.raw_description, t.amount_pence
               FROM transactions t
               WHERE t.account_id = ?""",
            (account_id,),
        ).fetchall()
        if int(row["transaction_id"]) not in excluded
    ]
    if not existing_rows or not incoming:
        return incoming, []

    by_amount: dict[int, list[tuple[int, date, str]]] = defaultdict(list)
    for row in existing_rows:
        parsed_dt = parse_iso_date(row["transaction_date"])
        if parsed_dt is None:
            continue
        by_amount[int(row["amount_pence"])].append((int(row["transaction_id"]), parsed_dt, str(row["raw_description"])))

    candidates: list[tuple[float, int, int]] = []
    for idx, (tx, _acct_key, _ref) in enumerate(incoming):
        tx_dt = parse_iso_date(tx.transaction_date)
        if tx_dt is None:
            continue
        for ex_id, ex_dt, ex_desc in by_amount.get(tx.amount_pence, ()):
            day_diff = abs((tx_dt - ex_dt).days)
            if day_diff > 2:
                continue
            sim = cross_source_merchant_score(tx.description, ex_desc)
            if sim < 0.75:
                continue
            score = sim + (0.20 if day_diff == 0 else (0.05 if day_diff == 1 else 0.0))
            candidates.append((score, idx, ex_id))

    candidates.sort(key=lambda item: item[0], reverse=True)
    matched_incoming: set[int] = set()
    matched_existing: set[int] = set()
    backfill: list[tuple[str, str, int, Transaction]] = []
    for _score, inc_idx, ex_id in candidates:
        if inc_idx in matched_incoming or ex_id in matched_existing:
            continue
        matched_incoming.add(inc_idx)
        matched_existing.add(ex_id)
        tx, acct_key, ref = incoming[inc_idx]
        backfill.append((acct_key, ref, ex_id, tx))

    remaining = [item for idx, item in enumerate(incoming) if idx not in matched_incoming]
    return remaining, backfill


def import_account_transactions(
    database: Path,
    *,
    report: SyncReport,
    parsed_items: list[tuple[Transaction, str, str]],
    account_uid: str,
    account_key: str,
    acct_id: int,
    acct_number: str,
    pseudo_filename: str,
    now_dt: datetime,
    dry_run: bool,
    resolve_alert_keys: list[str],
    check_coverage_gap: bool = False,
    before_commit: Callable[[int], None] | None = None,
) -> tuple[bool, str | None]:
    """Run Tier 1/2 dedup, optional gap check, classifier predictions, commit_import, and account state update.

    Returns (succeeded, error_message_or_none).
    """
    with open_db(database) as connection:
        known_ref_map = {
            (str(r[0]), str(r[1])): int(r[2])
            for r in connection.execute(
                "SELECT account_key, entry_reference, transaction_id FROM enable_banking_entry_refs WHERE account_key = ?",
                (account_key,),
            ).fetchall()
        }
        seen_refs: set[tuple[str, str]] = set()
        tier1_matched_tx_ids: set[int] = set()
        after_tier1: list[tuple[Transaction, str, str]] = []
        tier1_skipped = 0
        for item in parsed_items:
            _tx, key, ref = item
            pair = (key, ref)
            if ref and pair in known_ref_map:
                tier1_matched_tx_ids.add(known_ref_map[pair])
                tier1_skipped += 1
                continue
            if ref and pair in seen_refs:
                tier1_skipped += 1
                continue
            if ref:
                seen_refs.add(pair)
            after_tier1.append(item)

        novel, backfill_matches = match_existing_csv_rows(
            connection, acct_id, after_tier1, exclude_transaction_ids=tier1_matched_tx_ids,
        )
        report.duplicates_skipped += tier1_skipped + len(backfill_matches)

        if check_coverage_gap and parsed_items and not backfill_matches:
            latest_csv_row = connection.execute(
                """SELECT MAX(t.transaction_date)
                   FROM transactions t
                   WHERE t.account_id = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM enable_banking_entry_refs r WHERE r.transaction_id = t.transaction_id
                     )""",
                (acct_id,),
            ).fetchone()
            latest_csv_dt = parse_iso_date(latest_csv_row[0]) if latest_csv_row and latest_csv_row[0] else None
            oldest_api_dt = min((parse_iso_date(item[0].transaction_date) for item in parsed_items), default=None)
            if latest_csv_dt and oldest_api_dt and oldest_api_dt > latest_csv_dt + timedelta(days=1):
                report.coverage_gaps.append({
                    "account": acct_number,
                    "gap_start": (latest_csv_dt + timedelta(days=1)).isoformat(),
                    "gap_end": (oldest_api_dt - timedelta(days=1)).isoformat(),
                })

        if dry_run:
            for _k, _r, ex_id, tx in backfill_matches:
                report.matched_existing.append({
                    "account": acct_number,
                    "existing_transaction_id": ex_id,
                    "date": tx.transaction_date,
                    "description": tx.description,
                    "amount_pence": tx.amount_pence,
                })
            for tx, _k, _r in novel:
                report.would_import.append({
                    "account": acct_number,
                    "date": tx.transaction_date,
                    "description": tx.description,
                    "amount_pence": tx.amount_pence,
                })
            report.accounts_succeeded += 1
            return True, None

        if backfill_matches:
            connection.executemany(
                "INSERT OR IGNORE INTO enable_banking_entry_refs (account_key, entry_reference, transaction_id) VALUES (?, ?, ?)",
                [(key, ref, ex_id) for key, ref, ex_id, _tx in backfill_matches if ref],
            )
            connection.commit()

        max_booked_date = max((item[0].transaction_date for item in parsed_items), default=None)
        suggestions: dict[int, tuple[int, float]] = {}
        model_name_used: str | None = None
        transfer_rows: set[int] = set()
        transfer_existing_ids: set[int] = set()
        ref_by_row: dict[int, tuple[str, str]] = {}
        if novel:
            ref_by_row = {item[0].source_row_number: (item[1], item[2]) for item in novel}
            transactions = [item[0] for item in novel]
            transfer_rows, transfer_existing_ids = detect_internal_transfer_pairs(connection, transactions)
            model_transactions = [t for t in transactions if t.source_row_number not in transfer_rows]
            if model_transactions:
                try:
                    model = train_from_database(connection)
                except TrainingDataUnavailableError:
                    model = None
                else:
                    category_ids = {
                        str(row["name"]): int(row["category_id"])
                        for row in connection.execute("SELECT category_id, name FROM categories").fetchall()
                    }
                    predictions = predict_many(
                        model,
                        [(tx.description, tx.amount_pence) for tx in model_transactions],
                    )
                    for tx, (cat_name, confidence) in zip(model_transactions, predictions):
                        suggestions[tx.source_row_number] = (category_ids[cat_name], confidence)
                    model_name_used = MODEL_NAME
        else:
            transactions = []

    if novel:
        if before_commit is not None:
            before_commit(len(novel))
        digest_data = [
            {
                "account": item[1],
                "ref": item[2],
                "date": item[0].transaction_date,
                "description": item[0].description,
                "amount": item[0].amount_pence,
            }
            for item in novel
        ]
        digest = hashlib.sha256(
            json.dumps(digest_data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        pseudo_path = ROOT / "data" / pseudo_filename

        def _attach_entry_ref(conn: sqlite3.Connection, tx: Transaction, tx_id: int) -> None:
            key, ref = ref_by_row[tx.source_row_number]
            if ref:
                conn.execute(
                    "INSERT OR IGNORE INTO enable_banking_entry_refs (account_key, entry_reference, transaction_id) VALUES (?, ?, ?)",
                    (key, ref, tx_id),
                )

        try:
            commit_import(
                pseudo_path,
                database,
                transactions,
                digest,
                suggestions,
                model_name_used,
                transfer_rows,
                transfer_existing_ids,
                preserve_existing_account_names=True,
                on_transaction_inserted=_attach_entry_ref,
            )
            report.transactions_imported += len(transactions)
        except ValueError as exc:
            if "already imported" not in str(exc):
                return False, redact_secrets(str(exc))

    now_iso = iso_utc(now_dt)
    with open_db(database) as connection:
        connection.execute(
            """UPDATE enable_banking_accounts
               SET last_booked_date=NULLIF(MAX(COALESCE(last_booked_date, ''), ?), ''),
                   last_success_at=?, last_error_code=NULL, consecutive_failures=0,
                   retry_after_utc=NULL, updated_at=?
               WHERE account_uid=?""",
            (max_booked_date or "", now_iso, now_iso, account_uid),
        )
        resolve_alerts(connection, resolve_alert_keys, now_dt)
        connection.commit()
    report.accounts_succeeded += 1
    return True, None
