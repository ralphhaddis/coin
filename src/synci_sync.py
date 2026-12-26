#!/usr/bin/env python3
"""Connect a personal NatWest account through Synci (SimpleFIN protocol) and import transactions safely."""

from __future__ import annotations

import argparse
import base64
import getpass
import http.client
import ipaddress
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import bank_sync_core as bsc
from import_natwest import Transaction, canonical_uk_account_number


ROOT = bsc.ROOT
DATABASE = bsc.DEFAULT_DATABASE
CONFIG_FILE = Path.home() / ".config" / "coin" / "synci.json"
KEYCHAIN_SERVICE = "coin.synci"
MAX_LOOKBACK_DAYS = 90  # Full 90-day backtracking window (provider returns up to its retention limit)
INCREMENTAL_OVERLAP_DAYS = 7
COOLDOWN_HOURS = 6
WAKE_BACKOFF_SECONDS = (5.0, 15.0, 45.0)
TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504, 520, 522, 524})
PROVIDER_NAME = "Synci (SimpleFIN)"
USER_AGENT = "coin/2.0"

try:
    UK_TZ: ZoneInfo | timezone = ZoneInfo("Europe/London")
except ZoneInfoNotFoundError:
    UK_TZ = timezone.utc


class SynciError(bsc.BankSyncError):
    pass


redact_secrets = bsc.redact_secrets
create_db_backup = bsc.create_db_backup


def rollback_import(database: Path, import_id: int | None = None, *, force: bool = False) -> dict[str, object]:
    return bsc.rollback_import(database, import_id, force=force, error_cls=SynciError)


def dismiss_alert(database: Path, alert_key: str) -> None:
    bsc.dismiss_alert(database, alert_key, error_cls=SynciError)


def _is_forbidden_host(hostname: str | None) -> bool:
    if not hostname:
        return True
    host = hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost"} or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def decode_setup_token(token: str) -> str:
    """Base64-decode a SimpleFIN Setup Token and validate the claim URL against SSRF."""
    raw = (token or "").strip()
    if not raw:
        raise SynciError("Setup token is empty.", code="config_error")
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.b64decode(padded.encode("ascii"), validate=False).decode("utf-8").strip()
    except (UnicodeDecodeError, ValueError) as exc:
        raise SynciError("Setup token is not valid Base64.", code="config_error") from exc
    parsed = urllib.parse.urlparse(decoded)
    if (
        parsed.scheme != "https"
        or _is_forbidden_host(parsed.hostname)
        or parsed.username
        or parsed.password
    ):
        raise SynciError("Setup token decoded to an unsafe or invalid claim URL.", code="config_error")
    return decoded


def _validate_access_url(access_url: str) -> tuple[str, str, str]:
    """Return (credential_free_base_url, username, password)."""
    raw = (access_url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or _is_forbidden_host(parsed.hostname):
        raise SynciError("Access URL must use HTTPS on a public hostname.", code="config_error")
    if not parsed.username or not parsed.password:
        raise SynciError("Access URL is missing embedded HTTP Basic credentials.", code="config_error")
    username = urllib.parse.unquote(parsed.username)
    password = urllib.parse.unquote(parsed.password)
    port_part = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    base_url = f"https://{parsed.hostname}{port_part}{parsed.path.rstrip('/')}"
    return base_url, username, password


def save_access_url(access_url: str, config_file: Path | None = None) -> None:
    """Validate and atomically persist the Synci Access URL with owner-only 0600 permissions."""
    cfg = CONFIG_FILE if config_file is None else config_file
    _validate_access_url(access_url)
    bsc.atomic_write_json(cfg, {"access_url": access_url.strip()}, prefix=".synci-cfg-")


def load_access_url(config_file: Path | None = None) -> str:
    cfg = CONFIG_FILE if config_file is None else config_file
    env_url = os.environ.get("COIN_SYNCI_ACCESS_URL", "").strip()
    if env_url:
        _validate_access_url(env_url)
        return env_url
    if cfg.exists() or cfg.is_symlink():
        safe_path = bsc.validate_private_file(cfg, "Synci config file", error_cls=SynciError)
        try:
            data = json.loads(safe_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SynciError(f"Could not read {safe_path}: {redact_secrets(str(exc))}", code="config_error") from exc
        if isinstance(data, dict) and data.get("access_url"):
            url = str(data["access_url"]).strip()
            _validate_access_url(url)
            return url
    kc_url = bsc.keychain_get(KEYCHAIN_SERVICE, "access_url")
    if kc_url:
        _validate_access_url(kc_url)
        return kc_url
    raise SynciError(
        "Synci Access URL not configured. Run: ./.venv/bin/python src/synci_sync.py claim",
        code="config_error",
    )


def is_configured(config_file: Path | None = None) -> bool:
    cfg = CONFIG_FILE if config_file is None else config_file
    if os.environ.get("COIN_SYNCI_ACCESS_URL", "").strip():
        return True
    return cfg.is_file() and not cfg.is_symlink()


def claim_setup_token(token: str, config_file: Path | None = None) -> str:
    """Exchange a one-time SimpleFIN Setup Token for a permanent Access URL."""
    cfg = CONFIG_FILE if config_file is None else config_file
    claim_url = decode_setup_token(token)
    req = urllib.request.Request(
        claim_url,
        data=b"",
        method="POST",
        headers={"Accept": "text/plain", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            access_url = response.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SynciError(
                f"Setup token rejected (HTTP {exc.code}). It may already be claimed or expired — generate a new token in Synci.",
                code="auth_expired",
            ) from exc
        raise SynciError(f"Claim endpoint returned HTTP {exc.code}.", code="error") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SynciError(f"Network error claiming setup token: {redact_secrets(str(exc))}", code="offline") from exc

    save_access_url(access_url, cfg)
    return access_url


class SynciClient:
    def __init__(self, access_url: str, *, sleep_fn: Callable[[float], None] = time.sleep):
        self.base_url, self._username, self._password = _validate_access_url(access_url)
        self.sleep_fn = sleep_fn
        basic_raw = f"{self._username}:{self._password}".encode("utf-8")
        self._auth_header = f"Basic {base64.b64encode(basic_raw).decode('ascii')}"

    def fetch_accounts(
        self,
        *,
        start_date: date,
        end_date: date | None = None,
        account_ids: Sequence[str] | None = None,
    ) -> dict:
        start_ts = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc).timestamp())
        end_dt = (end_date or bsc.utc_now().date()) + timedelta(days=1)
        end_ts = int(datetime(end_dt.year, end_dt.month, end_dt.day, tzinfo=timezone.utc).timestamp())
        params: list[tuple[str, str | int]] = [
            ("start-date", start_ts),
            ("end-date", end_ts),
            ("version", 2),
        ]
        if account_ids:
            for aid in account_ids:
                cleaned_aid = str(aid).strip()
                if cleaned_aid:
                    params.append(("account", cleaned_aid))
        query = urllib.parse.urlencode(params, doseq=True)
        url = f"{self.base_url}/accounts?{query}"

        attempts = 1 + len(WAKE_BACKOFF_SECONDS)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            request = urllib.request.Request(
                url,
                method="GET",
                headers={
                    "Authorization": self._auth_header,
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    data = json.loads(response.read().decode("utf-8"))
                    if not isinstance(data, dict):
                        raise SynciError("SimpleFIN response must be a JSON object.", code="error")
                    return data
            except urllib.error.HTTPError as exc:
                detail = redact_secrets(exc.read().decode("utf-8", errors="replace"))
                if exc.code in (401, 403):
                    raise SynciError(
                        f"Synci credentials or bank consent rejected (HTTP {exc.code}): {detail}",
                        code="auth_expired",
                    ) from exc
                if exc.code == 402:
                    raise SynciError(
                        f"Synci subscription or trial requires attention (HTTP 402): {detail}",
                        code="auth_expired",
                    ) from exc
                if exc.code == 429:
                    retry_after = bsc.parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                    raise SynciError(
                        f"Synci rate limit reached (HTTP 429): {detail}",
                        code="rate_limited",
                        retry_after_seconds=retry_after,
                    ) from exc
                if exc.code in TRANSIENT_HTTP_CODES and attempt < len(WAKE_BACKOFF_SECONDS):
                    self.sleep_fn(WAKE_BACKOFF_SECONDS[attempt])
                    continue
                raise SynciError(f"Synci returned HTTP {exc.code}: {detail}", code="error") from exc
            except json.JSONDecodeError as exc:
                raise SynciError(f"Synci returned invalid JSON: {redact_secrets(str(exc))}", code="error") from exc
            except (
                urllib.error.URLError,
                TimeoutError,
                http.client.IncompleteRead,
                http.client.RemoteDisconnected,
                ssl.SSLError,
                OSError,
            ) as exc:
                last_exc = exc
                if attempt < len(WAKE_BACKOFF_SECONDS):
                    self.sleep_fn(WAKE_BACKOFF_SECONDS[attempt])
                    continue
                raise SynciError(f"Network error contacting Synci: {redact_secrets(str(exc))}", code="offline") from exc

        raise SynciError(f"Network error contacting Synci: {redact_secrets(str(last_exc))}", code="offline")


def _extract_canonical_from_account(account: dict) -> str | None:
    candidates: list[object] = [account.get("id"), account.get("name")]
    extra = account.get("extra")
    if isinstance(extra, dict):
        candidates.extend(extra.values())
    for item in candidates:
        if isinstance(item, str):
            canonical = canonical_uk_account_number(item)
            if canonical:
                return canonical
            for token in re.findall(r"GB\d{2}[A-Z]{4}\d{14}|\d{6}-\d{8}|\b\d{8}\b|\b\d{14}\b", item.upper()):
                canonical = canonical_uk_account_number(token)
                if canonical:
                    return canonical
    return None


def _resolve_linked_account(
    connection: sqlite3.Connection,
    account: dict,
    *,
    gbp_account_count: int,
) -> tuple[int, str, str]:
    raw_id = str(account.get("id") or "").strip()
    account_uid = f"synci:{raw_id}"
    account_label = str(account.get("name") or "NatWest account").strip()

    existing_map = connection.execute(
        """SELECT e.account_id, a.account_number, a.account_name
           FROM enable_banking_accounts e JOIN accounts a USING(account_id)
           WHERE e.account_uid = ?""",
        (account_uid,),
    ).fetchone()
    if existing_map:
        return int(existing_map["account_id"]), str(existing_map["account_number"]), str(existing_map["account_name"])

    all_local = connection.execute("SELECT account_id, account_number, account_name FROM accounts").fetchall()
    canonical = _extract_canonical_from_account(account)
    matched_row = None

    if canonical:
        for row in all_local:
            if canonical_uk_account_number(row["account_number"]) == canonical:
                matched_row = row
                break

    if matched_row is None:
        label_key = account_label.casefold()
        name_matches = [row for row in all_local if str(row["account_name"]).strip().casefold() == label_key]
        if len(name_matches) == 1:
            matched_row = name_matches[0]

    if matched_row is None and len(all_local) == 1 and gbp_account_count == 1:
        matched_row = all_local[0]

    if matched_row is None:
        connection.execute(
            "INSERT OR IGNORE INTO accounts (account_number, account_name) VALUES (?, ?)",
            (account_uid, account_label),
        )
        matched_row = connection.execute(
            "SELECT account_id, account_number, account_name FROM accounts WHERE account_number = ?",
            (account_uid,),
        ).fetchone()

    acct_id = int(matched_row["account_id"])
    acct_number = str(matched_row["account_number"])
    acct_name = str(matched_row["account_name"])
    connection.execute(
        """INSERT OR IGNORE INTO enable_banking_accounts
               (account_uid, account_id, identification_hash, canonical_number, display_name)
           VALUES (?, ?, ?, ?, ?)""",
        (account_uid, acct_id, account_uid, canonical, account_label),
    )
    connection.commit()
    return acct_id, acct_number, acct_name


def link_account(database: Path, synci_id: str, local_account_number: str) -> None:
    """Explicitly link a Synci account ID to an existing local accounts row."""
    clean_id = synci_id.removeprefix("synci:").strip()
    if not clean_id:
        raise SynciError("Synci account ID is empty.", code="config_error")
    account_uid = f"synci:{clean_id}"
    with bsc.open_db(database) as connection:
        bsc.ensure_sync_tables(connection)
        local_row = connection.execute(
            "SELECT account_id, account_number, account_name FROM accounts WHERE account_number = ?",
            (local_account_number.strip(),),
        ).fetchone()
        if local_row is None:
            canonical = canonical_uk_account_number(local_account_number)
            if canonical:
                for row in connection.execute("SELECT account_id, account_number, account_name FROM accounts").fetchall():
                    if canonical_uk_account_number(row["account_number"]) == canonical:
                        local_row = row
                        break
        if local_row is None:
            raise SynciError(f"Local account not found: {local_account_number}", code="config_error")
        connection.execute(
            """INSERT INTO enable_banking_accounts (account_uid, account_id, identification_hash, display_name)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(account_uid) DO UPDATE SET
                   account_id=excluded.account_id, updated_at=CURRENT_TIMESTAMP""",
            (account_uid, int(local_row["account_id"]), account_uid, str(local_row["account_name"])),
        )
        connection.commit()


def _parse_simplefin_transactions_safe(
    raw_transactions: list[dict],
    *,
    account_key: str,
    account_number: str,
    account_name: str,
) -> tuple[list[tuple[Transaction, str, str]], int]:
    """Parse settled SimpleFIN transactions using UK local dates, isolating malformed rows."""
    parsed: list[tuple[Transaction, str, str]] = []
    malformed = 0
    for row in raw_transactions:
        if not isinstance(row, dict):
            malformed += 1
            continue
        if row.get("pending"):
            continue
        posted = row.get("posted")
        if isinstance(posted, bool) or not isinstance(posted, (int, float)) or posted <= 0:
            continue
        raw_amount = row.get("amount")
        if raw_amount is None:
            malformed += 1
            continue
        try:
            tx_date = datetime.fromtimestamp(int(posted), tz=UK_TZ).date().isoformat()
            amount_pence = bsc.provider_pounds_to_pence(raw_amount, error_cls=SynciError)
        except (SynciError, ValueError, OverflowError, OSError):
            malformed += 1
            continue
        desc = str(row.get("description") or row.get("memo") or row.get("payee") or "").strip()[:500]
        if not desc:
            desc = "Open Banking transaction"
        tx_id = str(row.get("id") or "").strip()
        tx_type = "CRDT" if amount_pence >= 0 else "DBIT"
        tx = Transaction(
            source_row_number=len(parsed) + 1,
            transaction_date=tx_date,
            transaction_type=tx_type,
            description=desc,
            amount_pence=amount_pence,
            balance_pence=None,
            account_name=account_name,
            account_number=account_number,
        )
        parsed.append((tx, account_key, tx_id))
    return parsed, malformed


def _parse_simplefin_transactions(
    raw_transactions: list[dict],
    *,
    account_key: str,
    account_number: str,
    account_name: str,
) -> list[tuple[Transaction, str, str]]:
    parsed, _malformed = _parse_simplefin_transactions_safe(
        raw_transactions,
        account_key=account_key,
        account_number=account_number,
        account_name=account_name,
    )
    return parsed


def _extract_provider_errors(payload: dict) -> list[str]:
    messages: list[str] = []
    for err in payload.get("errors") or []:
        if err:
            messages.append(redact_secrets(str(err), 200))
    for item in payload.get("errlist") or []:
        if isinstance(item, dict):
            msg = item.get("msg") or item.get("code") or ""
            if msg:
                messages.append(redact_secrets(str(msg), 200))
        elif item:
            messages.append(redact_secrets(str(item), 200))
    return messages


def _is_auth_message(msg: str) -> bool:
    lowered = msg.casefold()
    return any(tok in lowered for tok in ("re-auth", "reauth", "consent", "expired", "revoked", "login", "authenticate"))


def _record_fetch_error_alert(
    database: Path,
    *,
    exc: SynciError,
    has_rows: bool,
    now_dt: datetime,
    notify_fn: Callable[[str, str], None],
) -> None:
    now_iso = bsc.iso_utc(now_dt)
    with bsc.open_db(database) as connection:
        bsc.ensure_sync_tables(connection)
        if exc.code == "rate_limited":
            retry_until = bsc.iso_utc(now_dt + timedelta(seconds=exc.retry_after_seconds or 3600))
            connection.execute(
                "UPDATE enable_banking_accounts SET last_error_code='rate_limited', retry_after_utc=?, updated_at=? WHERE account_uid LIKE 'synci:%'",
                (retry_until, now_iso),
            )
            bsc.record_rate_limit_alert(connection, provider_label="Synci", now_dt=now_dt, notify_fn=notify_fn)
        elif exc.code == "auth_expired":
            bsc.upsert_alert(
                connection, alert_key="consent_expired", severity="error",
                title="Coin: Synci / NatWest authorisation required",
                message=redact_secrets(str(exc), 200),
                now=now_dt, notify_cooldown_hours=24, notify_fn=notify_fn,
            )
        elif exc.code == "offline":
            connection.execute(
                "UPDATE enable_banking_accounts SET last_error_code='offline', consecutive_failures=consecutive_failures+1, updated_at=? WHERE account_uid LIKE 'synci:%'",
                (now_iso,),
            )
            max_fail_row = connection.execute(
                "SELECT COALESCE(MAX(consecutive_failures), 0) AS mf, MAX(last_success_at) AS ls FROM enable_banking_accounts WHERE account_uid LIKE 'synci:%'"
            ).fetchone()
            mf = int(max_fail_row["mf"]) if max_fail_row else 0
            last_ok = bsc.parse_iso_dt(max_fail_row["ls"]) if max_fail_row else None
            stale_hours = ((now_dt - last_ok).total_seconds() / 3600) if last_ok else 0.0
            if not has_rows:
                recent_off = connection.execute(
                    "SELECT COUNT(*) FROM (SELECT status FROM sync_runs ORDER BY run_id DESC LIMIT 2) WHERE status='offline'"
                ).fetchone()[0]
                mf = int(recent_off) + 1
            if mf >= 3 or stale_hours >= 36:
                bsc.upsert_alert(
                    connection, alert_key="sync_offline", severity="warn",
                    title="Coin: Bank sync unreachable",
                    message=f"Synci has failed {mf} times in a row (offline/DNS).",
                    now=now_dt, notify_cooldown_hours=24, notify_fn=notify_fn,
                )
        else:
            bsc.upsert_alert(
                connection, alert_key="synci_error", severity="error",
                title="Coin: Bank sync error",
                message=redact_secrets(str(exc), 200),
                now=now_dt, notify_cooldown_hours=24, notify_fn=notify_fn,
            )
        connection.commit()


def _sync_unlocked(
    client: SynciClient,
    database: Path,
    *,
    since: date | None = None,
    backfill: bool = False,
    dry_run: bool = False,
    force: bool = False,
    trigger: str = "manual",
    now: datetime | None = None,
    notify_fn: Callable[[str, str], None] = bsc.send_macos_notification,
) -> bsc.SyncReport:
    now_dt = now or bsc.utc_now()
    started_at = bsc.iso_utc(now_dt)
    report = bsc.SyncReport(dry_run=dry_run)
    today = now_dt.date()
    earliest_allowed = today - timedelta(days=MAX_LOOKBACK_DAYS)
    effective_force = force or backfill
    backup_created = False

    if not database.is_file():
        raise SynciError("Database is not initialized. Run ./.venv/bin/python src/setup.py first.", code="config_error")
    with bsc.open_db(database) as connection:
        bsc.require_initialized_db(connection, error_cls=SynciError)
        bsc.ensure_sync_tables(connection)
        rows = connection.execute(
            "SELECT account_uid, last_booked_date, last_success_at, retry_after_utc FROM enable_banking_accounts WHERE account_uid LIKE 'synci:%'"
        ).fetchall()
    if not dry_run:
        try:
            bsc.maybe_create_weekly_backup(database, now=now_dt, keep=7)
        except OSError:
            pass
    linked_ids = [str(r["account_uid"]).removeprefix("synci:").strip() for r in rows if r["account_uid"]]

    if not effective_force and not dry_run and rows:
        retry_dts = [bsc.parse_iso_dt(r["retry_after_utc"]) for r in rows]
        active_retry = max((d for d in retry_dts if d and now_dt < d), default=None)
        if active_retry:
            report.status = "rate_limited"
            report.error_code = "rate_limited"
            report.error_summary = f"Rate-limit cooldown active until {bsc.iso_utc(active_retry)}"
            bsc.record_sync_run(database, started_at=started_at, trigger=trigger, report=report)
            return report
        if trigger == "scheduled":
            last_oks = [bsc.parse_iso_dt(r["last_success_at"]) for r in rows]
            newest_ok = max((d for d in last_oks if d), default=None)
            if newest_ok and (now_dt - newest_ok).total_seconds() < COOLDOWN_HOURS * 3600:
                report.status = "ok"
                return report

    if backfill:
        start_date = earliest_allowed
    elif since is not None:
        start_date = max(since, earliest_allowed)
    elif not rows or any(not (r["last_booked_date"] or "").strip() for r in rows):
        start_date = earliest_allowed
    else:
        booked_dates = [bsc.parse_iso_date(r["last_booked_date"]) for r in rows]
        oldest_booked = min((d for d in booked_dates if d), default=None)
        start_date = max(oldest_booked - timedelta(days=INCREMENTAL_OVERLAP_DAYS), earliest_allowed) if oldest_booked else earliest_allowed

    try:
        payload = client.fetch_accounts(start_date=start_date, end_date=today, account_ids=linked_ids or None)
        # Some SimpleFIN providers (including Synci) return empty transaction arrays on discovery calls
        # until explicit account=<id> parameters are supplied.
        if not linked_ids and isinstance(payload, dict):
            discovered_gbp_ids = [
                str(a.get("id")).strip()
                for a in (payload.get("accounts") or [])
                if isinstance(a, dict)
                and str(a.get("currency") or "").upper() == "GBP"
                and str(a.get("id") or "").strip()
            ]
            has_any_tx = any(
                bool(a.get("transactions"))
                for a in (payload.get("accounts") or [])
                if isinstance(a, dict)
            )
            if discovered_gbp_ids and not has_any_tx:
                payload = client.fetch_accounts(
                    start_date=start_date,
                    end_date=today,
                    account_ids=discovered_gbp_ids,
                )
    except SynciError as exc:
        report.status = exc.code if exc.code in {"auth_expired", "rate_limited", "offline"} else "error"
        report.error_code = exc.code
        report.error_summary = redact_secrets(str(exc))
        if not dry_run:
            _record_fetch_error_alert(database, exc=exc, has_rows=bool(rows), now_dt=now_dt, notify_fn=notify_fn)
            bsc.record_sync_run(database, started_at=started_at, trigger=trigger, report=report)
        raise

    provider_errors = _extract_provider_errors(payload)
    raw_accounts = [a for a in (payload.get("accounts") or []) if isinstance(a, dict)]
    gbp_accounts = [a for a in raw_accounts if str(a.get("currency") or "").upper() == "GBP"]
    report.non_gbp_skipped += len(raw_accounts) - len(gbp_accounts)

    if provider_errors and not dry_run:
        combined = "; ".join(provider_errors)
        is_auth = any(_is_auth_message(m) for m in provider_errors)
        with bsc.open_db(database) as connection:
            bsc.upsert_alert(
                connection,
                alert_key="consent_expired" if is_auth else "synci_provider_error",
                severity="error" if is_auth else "warn",
                title="Coin: NatWest re-authorisation needed" if is_auth else "Coin: Bank connection warning",
                message=combined[:220],
                now=now_dt,
                notify_cooldown_hours=24,
                notify_fn=notify_fn,
            )

    errors: list[tuple[str, str]] = []
    if provider_errors:
        code = "auth_expired" if any(_is_auth_message(m) for m in provider_errors) else "error"
        errors.append((code, "; ".join(provider_errors)))

    resolve_keys = ["sync_offline", "rate_limited", "synci_error"]
    if not provider_errors:
        resolve_keys.extend(["synci_provider_error", "consent_expired"])

    def _maybe_backup(novel_count: int) -> None:
        nonlocal backup_created
        if not backup_created and (backfill or novel_count >= 25):
            create_db_backup(database, label="backfill" if backfill else "sync")
            backup_created = True

    for account in gbp_accounts:
        raw_id = str(account.get("id") or "").strip()
        if not raw_id:
            continue
        account_uid = f"synci:{raw_id}"
        report.accounts_attempted += 1

        with bsc.open_db(database) as connection:
            acct_id, acct_number, acct_name = _resolve_linked_account(
                connection, account, gbp_account_count=len(gbp_accounts),
            )

        parsed_items, malformed_count = _parse_simplefin_transactions_safe(
            account.get("transactions") or [],
            account_key=account_uid,
            account_number=acct_number,
            account_name=acct_name,
        )
        if malformed_count:
            report.malformed_rows_skipped += malformed_count
            errors.append(("warning", f"Skipped {malformed_count} malformed transaction row(s) on {acct_name}"))

        ok, err_msg = bsc.import_account_transactions(
            database,
            report=report,
            parsed_items=parsed_items,
            account_uid=account_uid,
            account_key=account_uid,
            acct_id=acct_id,
            acct_number=acct_number,
            pseudo_filename=f"synci-{raw_id}-{today.isoformat()}.json",
            now_dt=now_dt,
            dry_run=dry_run,
            resolve_alert_keys=resolve_keys,
            check_coverage_gap=True,
            before_commit=_maybe_backup,
        )
        if not ok and err_msg:
            errors.append(("error", err_msg))

    hard_errors = [(c, m) for c, m in errors if c != "warning"]
    warnings = [m for c, m in errors if c == "warning"]
    if hard_errors:
        report.error_code = hard_errors[0][0]
        report.error_summary = redact_secrets("; ".join([m for _c, m in hard_errors] + warnings))
        report.status = "partial" if report.accounts_succeeded > 0 else hard_errors[0][0]
    else:
        report.status = "ok"
        notes: list[str] = list(warnings)
        for gap in report.coverage_gaps:
            notes.append(f"Date gap on {gap['account']}: {gap['gap_start']} to {gap['gap_end']} (import CSV to fill)")
        if notes:
            report.error_summary = redact_secrets("; ".join(notes))

    bsc.record_sync_run(database, started_at=started_at, trigger=trigger, report=report)
    return report


def sync(
    client: SynciClient,
    database: Path = DATABASE,
    *,
    lock_file: Path | None = None,
    since: date | None = None,
    backfill: bool = False,
    dry_run: bool = False,
    force: bool = False,
    trigger: str = "manual",
    now: datetime | None = None,
    notify_fn: Callable[[str, str], None] = bsc.send_macos_notification,
) -> bsc.SyncReport:
    """Acquire an exclusive lockfile and run a hardened incremental Synci sync."""
    effective_lock = lock_file or (database.parent / "bank_sync.lock")
    return bsc.run_with_sync_lock(
        effective_lock,
        lambda: _sync_unlocked(
            client,
            database,
            since=since,
            backfill=backfill,
            dry_run=dry_run,
            force=force,
            trigger=trigger,
            now=now,
            notify_fn=notify_fn,
        ),
        error_cls=SynciError,
    )


def get_sync_status(database: Path = DATABASE, config_file: Path | None = None) -> dict[str, object]:
    cfg = CONFIG_FILE if config_file is None else config_file
    status = bsc.get_sync_status(database)
    status["configured"] = is_configured(cfg)
    status["provider"] = PROVIDER_NAME
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    claim_p = sub.add_parser("claim", help="Exchange a one-time Synci SimpleFIN Setup Token for an Access URL")
    claim_p.add_argument("--token", default=None, help="Base64 SimpleFIN setup token (omit to enter interactively)")

    sync_p = sub.add_parser("sync", help="Fetch and import settled GBP transactions from Synci")
    sync_p.add_argument("--database", type=Path, default=DATABASE)
    sync_p.add_argument("--since", type=str, default=None, help="Override start date (YYYY-MM-DD, capped at 90d)")
    sync_p.add_argument("--backfill", action="store_true", help="Scan full 90-day window and import any missing transactions")
    sync_p.add_argument("--dry-run", action="store_true", help="Preview matches and new rows without writing")
    sync_p.add_argument("--force", action="store_true", help="Bypass 6-hour cooldown")
    sync_p.add_argument("--trigger", choices=("manual", "scheduled"), default="manual")

    status_p = sub.add_parser("status", help="Inspect sync status, runs, and active alerts")
    status_p.add_argument("--database", type=Path, default=DATABASE)

    accts_p = sub.add_parser("accounts", help="List available Synci accounts")
    accts_p.add_argument("--database", type=Path, default=DATABASE)

    link_p = sub.add_parser("link-account", help="Link a Synci account ID to an existing local account number")
    link_p.add_argument("synci_id")
    link_p.add_argument("local_account_number")
    link_p.add_argument("--database", type=Path, default=DATABASE)

    rb_last_p = sub.add_parser("rollback-last", help="Revert the most recent Synci import batch")
    rb_last_p.add_argument("--database", type=Path, default=DATABASE)
    rb_last_p.add_argument("--force", action="store_true", help="Detach training_examples references if present")

    rb_id_p = sub.add_parser("rollback-import", help="Revert a specific import batch by import_id")
    rb_id_p.add_argument("import_id", type=int)
    rb_id_p.add_argument("--database", type=Path, default=DATABASE)
    rb_id_p.add_argument("--force", action="store_true", help="Detach training_examples references if present")

    args = parser.parse_args()
    try:
        if args.action == "rollback-last":
            result = rollback_import(args.database.expanduser().resolve(), None, force=args.force)
            print(f"Rolled back import {result['import_id']} ({result['filename']}): removed {result['transactions_removed']} transaction(s).")
            return 0

        if args.action == "rollback-import":
            result = rollback_import(args.database.expanduser().resolve(), args.import_id, force=args.force)
            print(f"Rolled back import {result['import_id']} ({result['filename']}): removed {result['transactions_removed']} transaction(s).")
            return 0
        if args.action == "claim":
            token = args.token if args.token is not None else getpass.getpass("Paste Synci SimpleFIN Setup Token: ")
            claim_setup_token(token)
            print(f"Synci Access URL saved securely to {CONFIG_FILE} (0600).")
            print("Next run: ./.venv/bin/python src/synci_sync.py sync --dry-run")
            return 0

        if args.action == "status":
            print(json.dumps(get_sync_status(args.database.expanduser().resolve()), indent=2))
            return 0

        if args.action == "link-account":
            link_account(args.database.expanduser().resolve(), args.synci_id, args.local_account_number)
            print(f"Linked Synci account {args.synci_id} -> {args.local_account_number}.")
            return 0

        client = SynciClient(load_access_url())
        if args.action == "accounts":
            data = client.fetch_accounts(start_date=bsc.utc_now().date() - timedelta(days=7))
            for acct in data.get("accounts") or []:
                print(f"{acct.get('name')}\t{acct.get('currency')}\tid={acct.get('id')}\tbalance={acct.get('balance')}")
            return 0

        since_date = None
        if args.since:
            since_date = bsc.parse_iso_date(args.since)
            if since_date is None:
                raise SynciError(f"Invalid --since date (expected YYYY-MM-DD): {args.since}", code="config_error")
        report = sync(
            client,
            args.database.expanduser().resolve(),
            since=since_date,
            backfill=args.backfill,
            dry_run=args.dry_run,
            force=args.force,
            trigger=args.trigger,
        )
        if args.dry_run:
            print(json.dumps({
                "status": report.status,
                "would_import_count": len(report.would_import),
                "matched_existing_count": len(report.matched_existing),
                "duplicates_skipped": report.duplicates_skipped,
                "non_gbp_skipped": report.non_gbp_skipped,
                "malformed_rows_skipped": report.malformed_rows_skipped,
                "coverage_gaps": report.coverage_gaps,
                "would_import": report.would_import,
                "matched_existing": report.matched_existing,
            }, indent=2))
            return 0
        print(
            f"Sync {report.status}: {report.transactions_imported} imported, "
            f"{report.duplicates_skipped} skipped, "
            f"{report.accounts_succeeded}/{report.accounts_attempted} accounts succeeded."
        )
        for gap in report.coverage_gaps:
            print(f"Notice: Date gap on {gap['account']} from {gap['gap_start']} to {gap['gap_end']} (import a NatWest CSV to fill).")
        if args.trigger == "scheduled" and report.status in {"ok", "partial"}:
            try:
                import spending_alerts
                spending_alerts.evaluate_and_notify(args.database.expanduser().resolve(), scheduled=True)
            except Exception as alert_exc:
                print(f"Note: Spending alert evaluation skipped: {redact_secrets(str(alert_exc))}", file=sys.stderr)
        if report.error_summary:
            print(f"Note/Error: {redact_secrets(report.error_summary)}", file=sys.stderr)
            return 1 if report.status not in {"ok", "partial"} else 0
        return 0
    except (bsc.BankSyncError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"Error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
