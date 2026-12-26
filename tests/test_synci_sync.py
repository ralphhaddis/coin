#!/usr/bin/env python3
"""Comprehensive unit tests for Synci (SimpleFIN) integration, security, dedup, alerts, and web UI."""

from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

import enable_banking as eb  # noqa: E402
import import_natwest as nw  # noqa: E402
import setup  # noqa: E402
import synci_sync as ss  # noqa: E402
import web  # noqa: E402


class FakeResponse:
    def __init__(self, body: str):
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeSynciClient:
    def __init__(self, payload: dict | None = None, error: Exception | None = None):
        self.payload = payload or {"errlist": [], "accounts": []}
        self.error = error
        self.calls: list[tuple[date, date | None]] = []

    def fetch_accounts(self, *, start_date: date, end_date: date | None = None, account_ids=None) -> dict:
        self.calls.append((start_date, end_date))
        if self.error is not None:
            raise self.error
        return self.payload


class SynciSyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "test.sqlite"
        self.cfg_path = self.root / "synci.json"
        self.lock_path = self.root / "bank_sync.lock"
        self.notifications: list[tuple[str, str]] = []
        setup.initialize_database(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _notify(self, title: str, message: str) -> None:
        self.notifications.append((title, message))

    def _insert_csv_row(self, *, acct_num: str, acct_name: str, tx_date: str, desc: str, amt: int, bal: int) -> int:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("INSERT OR IGNORE INTO accounts (account_number, account_name) VALUES (?, ?)", (acct_num, acct_name))
            acct_id = conn.execute("SELECT account_id FROM accounts WHERE account_number=?", (acct_num,)).fetchone()[0]
            imp = conn.execute("SELECT import_id FROM imports WHERE file_sha256='csv-seed'").fetchone()
            imp_id = imp[0] if imp else conn.execute(
                "INSERT INTO imports (filename, file_sha256, row_count) VALUES ('stmt.csv', 'csv-seed', 1)"
            ).lastrowid
            row_num = conn.execute("SELECT COALESCE(MAX(source_row_number),0) FROM transactions WHERE import_id=?", (imp_id,)).fetchone()[0] + 1
            tx_id = conn.execute(
                """INSERT INTO transactions
                       (account_id, import_id, source_row_number, transaction_date, transaction_type,
                        raw_description, amount_pence, balance_pence, category_source, review_required)
                   VALUES (?, ?, ?, ?, 'POS', ?, ?, ?, 'unreviewed', 1)""",
                (acct_id, imp_id, row_num, tx_date, desc, amt, bal),
            ).lastrowid
            conn.commit()
            return int(tx_id)

    def test_setup_token_decode_ssrf_and_claim_flow(self) -> None:
        # Reject unsafe URLs
        for bad_url in (
            "http://api.synci.io/simplefin/claim/abc",
            "https://localhost/simplefin/claim/abc",
            "https://127.0.0.1/claim/abc",
            "https://10.0.0.1/claim/abc",
            "https://192.168.1.10/claim/abc",
            "https://169.254.169.254/latest/meta-data",
            "https://user:pass@api.synci.io/claim/abc",
        ):
            token = base64.b64encode(bad_url.encode()).decode()
            with self.assertRaises(ss.SynciError):
                ss.decode_setup_token(token)

        # Valid claim URL exchanges via POST and saves atomically with 0600 mode
        good_url = "https://api.synci.io/simplefin/claim/demo-token"
        token = base64.b64encode(good_url.encode()).decode().rstrip("=")
        access_url = "https://alice:s3cr3t@api.synci.io/simplefin"
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(access_url)) as mock_open:
            claimed = ss.claim_setup_token(token, self.cfg_path)
            self.assertEqual(claimed, access_url)
            req = mock_open.call_args[0][0]
            self.assertEqual(req.method, "POST")
            self.assertEqual(req.full_url, good_url)
            self.assertEqual(req.get_header("User-agent"), ss.USER_AGENT)

        self.assertEqual(stat.S_IMODE(self.cfg_path.stat().st_mode), 0o600)
        self.assertEqual(ss.redact_secrets(f"Failed calling {access_url}/accounts with Basic YWxpY2U6czNjcjN0"),
                         "Failed calling https://[REDACTED]@api.synci.io/simplefin/accounts with Basic [REDACTED]")

    def test_client_basic_auth_header_and_query_params(self) -> None:
        client = ss.SynciClient("https://user1:pass%21@api.synci.io/simplefin", sleep_fn=lambda _: None)
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse('{"errlist":[],"accounts":[]}')) as mock_open:
            client.fetch_accounts(
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 26),
                account_ids=["id1", "id2"],
            )
            req = mock_open.call_args[0][0]
            # Credentials MUST NOT appear in the URL
            self.assertNotIn("user1", req.full_url)
            self.assertNotIn("pass", req.full_url)
            self.assertIn("start-date=", req.full_url)
            self.assertIn("end-date=", req.full_url)
            self.assertIn("version=2", req.full_url)
            self.assertIn("account=id1", req.full_url)
            self.assertIn("account=id2", req.full_url)
            self.assertNotIn("pending=1", req.full_url)
            expected_auth = "Basic " + base64.b64encode(b"user1:pass!").decode()
            self.assertEqual(req.get_header("Authorization"), expected_auth)
            self.assertEqual(req.get_header("User-agent"), ss.USER_AGENT)

        # HTTP 402 -> auth_expired
        err_402 = urllib.error.HTTPError("https://api.synci.io/simplefin/accounts", 402, "Payment Required", {}, io.BytesIO(b"trial expired"))
        with mock.patch("urllib.request.urlopen", side_effect=err_402):
            with self.assertRaises(ss.SynciError) as ctx:
                client.fetch_accounts(start_date=date(2026, 12, 1))
            self.assertEqual(ctx.exception.code, "auth_expired")

    def test_transaction_parsing_pending_epoch_currency_and_precision(self) -> None:
        ts = int(datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc).timestamp())
        parsed = ss._parse_simplefin_transactions(
            [
                {"id": "t1", "posted": ts, "amount": "-12.34", "description": "  COSTA  "},
                {"id": "t2", "posted": 0, "pending": True, "amount": "-5.00", "description": "PENDING HOLD"},
                {"id": "t3", "posted": 0, "amount": "-9.00", "description": "NO POSTED DATE"},
                {"id": "t4", "posted": ts, "amount": "2500.00", "memo": "SALARY"},
            ],
            account_key="synci:a1",
            account_number="12345678",
            account_name="Select",
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0][0].transaction_date, "2026-12-20")
        self.assertEqual(parsed[0][0].amount_pence, -1234)
        self.assertEqual(parsed[0][0].description, "COSTA")
        self.assertIsNone(parsed[0][0].balance_pence)
        self.assertEqual(parsed[1][0].amount_pence, 250000)
        self.assertEqual(parsed[1][0].description, "SALARY")

    def test_account_linking_and_four_tier_dedup(self) -> None:
        today = date.today()
        d0_ts = int(datetime(today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc).timestamp())
        d_prev = today - timedelta(days=1)
        d_prev_ts = int(datetime(d_prev.year, d_prev.month, d_prev.day, 10, 0, tzinfo=timezone.utc).timestamp())

        csv_tesco = self._insert_csv_row(
            acct_num="'601234-12345678", acct_name="My NatWest Select",
            tx_date=today.isoformat(), desc="1234 26DEC26 C , TESCO STORES 4321 , BATH GB", amt=-1250, bal=50000,
        )
        csv_coffee = self._insert_csv_row(
            acct_num="'601234-12345678", acct_name="My NatWest Select",
            tx_date=d_prev.isoformat(), desc="COSTA COFFEE", amt=-380, bal=49620,
        )

        # Single local account + single GBP Synci account (plus 1 EUR account that must be skipped)
        payload = {
            "errlist": [],
            "accounts": [
                {
                    "id": "ACC-EUR-1", "name": "Euro Account", "currency": "EUR", "balance": "100.00",
                    "transactions": [{"id": "eur-1", "posted": d0_ts, "amount": "-10.00", "description": "BERLIN CAFE"}],
                },
                {
                    "id": "ACC-NW-1", "name": "NatWest Current", "currency": "GBP", "balance": "492.40",
                    "transactions": [
                        {"id": "sf-tesco", "posted": d_prev_ts, "amount": "-12.50", "description": "TESCO STORES"},
                        {"id": "sf-coffee-1", "posted": d_prev_ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                        {"id": "sf-coffee-2", "posted": d_prev_ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                        {"id": "sf-pend", "posted": 0, "pending": True, "amount": "-9.99", "description": "PENDING"},
                    ],
                },
            ],
        }
        client = FakeSynciClient(payload=payload)

        # Dry run writes nothing
        dry = ss.sync(client, self.db_path, lock_file=self.lock_path, dry_run=True, notify_fn=self._notify)
        self.assertEqual(dry.non_gbp_skipped, 1)
        self.assertEqual(len(dry.matched_existing), 2)
        self.assertEqual(len(dry.would_import), 1)

        # Real sync
        rep = ss.sync(client, self.db_path, lock_file=self.lock_path, notify_fn=self._notify)
        self.assertEqual(rep.status, "ok")
        self.assertEqual(rep.duplicates_skipped, 2)
        self.assertEqual(rep.transactions_imported, 1)
        self.assertEqual(rep.non_gbp_skipped, 1)

        with sqlite3.connect(self.db_path) as conn:
            # Preserved CSV account_number & account_name with zero duplicate account rows
            self.assertEqual(
                conn.execute("SELECT account_number, account_name FROM accounts").fetchall(),
                [("'601234-12345678", "My NatWest Select")],
            )
            refs = {r[0]: r[1] for r in conn.execute("SELECT entry_reference, transaction_id FROM enable_banking_entry_refs")}
            self.assertEqual(refs["sf-tesco"], csv_tesco)
            self.assertEqual(refs["sf-coffee-1"], csv_coffee)
            self.assertIn("sf-coffee-2", refs)

            # Tier 4 reverse CSV dedup
            incoming_csv = [
                nw.Transaction(1, d_prev.isoformat(), "POS", "1234 25DEC26 C , COSTA COFFEE , BATH GB", -380, 49240, "My NatWest Select", "'601234-12345678"),
                nw.Transaction(2, d_prev.isoformat(), "POS", "1234 25DEC26 C , COSTA COFFEE , BATH GB", -380, 48860, "My NatWest Select", "'601234-12345678"),
            ]
            retained, skipped = nw.remove_already_imported_rows(conn, incoming_csv)
            self.assertEqual(skipped, 1)
            self.assertEqual(len(retained), 1)

    def test_explicit_link_account(self) -> None:
        self._insert_csv_row(acct_num="'601234-11111111", acct_name="Account A", tx_date="2026-12-01", desc="X", amt=-100, bal=1000)
        self._insert_csv_row(acct_num="'601234-22222222", acct_name="Account B", tx_date="2026-12-01", desc="Y", amt=-200, bal=2000)
        ss.link_account(self.db_path, "ACC-B", "22222222")
        with sqlite3.connect(self.db_path) as conn:
            mapped = conn.execute(
                "SELECT a.account_number FROM enable_banking_accounts e JOIN accounts a USING(account_id) WHERE e.account_uid='synci:ACC-B'"
            ).fetchone()[0]
            self.assertEqual(mapped, "'601234-22222222")

    def test_errlist_offline_rate_limit_and_web_provider_selection(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        # Offline #1 & #2 suppressed, #3 notifies
        off = FakeSynciClient(error=ss.SynciError("dns error", code="offline"))
        for h in (0, 1):
            with self.assertRaises(ss.SynciError):
                ss.sync(off, self.db_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=h), notify_fn=self._notify)
        self.assertEqual(len(self.notifications), 0)
        with self.assertRaises(ss.SynciError):
            ss.sync(off, self.db_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=2), notify_fn=self._notify)
        self.assertEqual(len(self.notifications), 1)

        # Partial errlist warns about re-auth WITHOUT discarding valid account data
        ts = int(datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc).timestamp())
        partial = FakeSynciClient(payload={
            "errlist": [{"code": "reauth", "msg": "Please re-authenticate NatWest consent"}],
            "accounts": [{
                "id": "ACC-1", "name": "Select", "currency": "GBP", "balance": "100.00",
                "transactions": [{"id": "tx-ok", "posted": ts, "amount": "-7.50", "description": "BOOTS"}],
            }],
        })
        rep = ss.sync(partial, self.db_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=3), notify_fn=self._notify)
        self.assertEqual(rep.status, "partial")
        self.assertEqual(rep.transactions_imported, 1)
        status = ss.get_sync_status(self.db_path, self.cfg_path)
        active_keys = {a["alert_key"] for a in status["active_alerts"]}
        self.assertIn("consent_expired", active_keys)
        self.assertNotIn("sync_offline", active_keys)

        # Clean sync resolves consent_expired
        clean = FakeSynciClient(payload={"errlist": [], "accounts": []})
        ss.sync(clean, self.db_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=4), notify_fn=self._notify)
        # Re-sync with healthy account clears consent_expired
        clean_acct = FakeSynciClient(payload={
            "errlist": [],
            "accounts": [{"id": "ACC-1", "name": "Select", "currency": "GBP", "balance": "100.00", "transactions": []}],
        })
        ss.sync(clean_acct, self.db_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=5), notify_fn=self._notify)
        self.assertEqual(ss.get_sync_status(self.db_path, self.cfg_path)["active_alerts"], [])

        # Web UI auto-selects Synci when configured
        ss.save_access_url("https://u:p@api.synci.io/simplefin", self.cfg_path)
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(ss, "CONFIG_FILE", self.cfg_path):
            self.assertEqual(web._active_bank_provider(), "synci")
            html_out = web.imports_page()
            self.assertIn("<h2>Bank sync</h2>", html_out)
            self.assertIn('data-bank-provider="Synci (SimpleFIN)"', html_out)
            self.assertIn("bank-indicator", html_out)

    def test_id_rotation_same_day_duplicates_backup_and_rollback(self) -> None:
        today = date.today()
        ts = int(datetime(today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc).timestamp())
        self._insert_csv_row(
            acct_num="'601234-12345678", acct_name="Main",
            tx_date=today.isoformat(), desc="COSTA COFFEE", amt=-380, bal=10000,
        )
        # First backfill: imports 1 extra same-day coffee (total 2 in DB) AND creates hot backup
        client1 = FakeSynciClient(payload={
            "errlist": [],
            "accounts": [{
                "id": "ACC-1", "name": "Main", "currency": "GBP", "balance": "92.40",
                "transactions": [
                    {"id": "old-id-1", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                    {"id": "old-id-2", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                ],
            }],
        })
        rep1 = ss.sync(client1, self.db_path, lock_file=self.lock_path, backfill=True, notify_fn=self._notify)
        self.assertEqual(rep1.transactions_imported, 1)
        self.assertEqual(rep1.duplicates_skipped, 1)

        # Confirm valid SQLite hot backup exists
        backups = list((self.db_path.parent / "backups").glob("coin.before-backfill-*.sqlite"))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as bconn:
            # Backup was taken BEFORE the backfill inserted the 2nd coffee!
            self.assertEqual(bconn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 1)

        # Simulate provider ID rotation after 90-day re-auth (both coffees get brand-new IDs)
        client_rotated = FakeSynciClient(payload={
            "errlist": [],
            "accounts": [{
                "id": "ACC-1", "name": "Main", "currency": "GBP", "balance": "92.40",
                "transactions": [
                    {"id": "new-id-1", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                    {"id": "new-id-2", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                ],
            }],
        })
        rep_rot = ss.sync(client_rotated, self.db_path, lock_file=self.lock_path, force=True, notify_fn=self._notify)
        self.assertEqual(rep_rot.transactions_imported, 0)
        self.assertEqual(rep_rot.duplicates_skipped, 2)

        # Verify rotated IDs were backfilled onto the 2 distinct existing rows
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 2)
            mapped_new = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT entry_reference, transaction_id FROM enable_banking_entry_refs WHERE entry_reference LIKE 'new-id-%'"
                )
            }
            self.assertEqual(len(mapped_new), 2)
            self.assertEqual(len(set(mapped_new.values())), 2)

        # Now add a 3rd genuine identical same-day coffee (old-id-1 & old-id-2 matched by Tier 1!) -> imports ONLY the 3rd!
        client_third = FakeSynciClient(payload={
            "errlist": [],
            "accounts": [{
                "id": "ACC-1", "name": "Main", "currency": "GBP", "balance": "88.60",
                "transactions": [
                    {"id": "new-id-1", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                    {"id": "new-id-2", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                    {"id": "new-id-3", "posted": ts, "amount": "-3.80", "description": "COSTA COFFEE"},
                ],
            }],
        })
        rep_third = ss.sync(client_third, self.db_path, lock_file=self.lock_path, force=True, notify_fn=self._notify)
        self.assertEqual(rep_third.transactions_imported, 1)
        self.assertEqual(rep_third.duplicates_skipped, 2)

        # Test rollback safety: linking a manual training example blocks rollback unless force=True
        with sqlite3.connect(self.db_path) as conn:
            last_tx_id = conn.execute("SELECT MAX(transaction_id) FROM transactions").fetchone()[0]
            cat_id = conn.execute("SELECT category_id FROM categories WHERE name='Going out'").fetchone()[0]
            ti_id = conn.execute("INSERT INTO training_imports (filename, file_sha256, row_count) VALUES ('m.csv', 'mh-1', 1)").lastrowid
            conn.execute(
                """INSERT INTO training_examples
                       (training_import_id, source_row_number, transaction_date, description, description_key,
                        amount_pence, account_name, account_name_key, source_category, category_id, source_transaction_id, label_origin)
                   VALUES (?, 1, ?, 'COSTA COFFEE', 'costa coffee', -380, 'Main', 'main', 'Going out', ?, ?, 'manual')""",
                (ti_id, today.isoformat(), cat_id, last_tx_id),
            )
            conn.commit()
        with self.assertRaises(ss.SynciError):
            ss.rollback_import(self.db_path)

        rb = ss.rollback_import(self.db_path, force=True)
        self.assertEqual(rb["transactions_removed"], 1)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 2)
            # training_examples row preserved with detached source_transaction_id
            src_tx = conn.execute("SELECT source_transaction_id FROM training_examples").fetchone()[0]
            self.assertIsNone(src_tx)
            # new-id-3 entry ref cascaded away
            self.assertIsNone(conn.execute("SELECT 1 FROM enable_banking_entry_refs WHERE entry_reference='new-id-3'").fetchone())

    def test_internal_and_unsynced_saver_transfer_detection(self) -> None:
        today = date.today()
        d_prev = today - timedelta(days=1)
        ts_today = int(datetime(today.year, today.month, today.day, 10, 0, tzinfo=timezone.utc).timestamp())
        ts_prev = int(datetime(d_prev.year, d_prev.month, d_prev.day, 18, 0, tzinfo=timezone.utc).timestamp())

        # Seed 3 accounts: 2 synced + 1 unsynced Saver
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('601234-11111111', 'MainOne')")
            conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('601234-22222222', 'MainTwo')")
            conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('601234-33333333', 'Saver')")
            conn.commit()
        ss.link_account(self.db_path, "ACC-1", "601234-11111111")
        ss.link_account(self.db_path, "ACC-2", "601234-22222222")

        client = FakeSynciClient(payload={
            "errlist": [],
            "accounts": [
                {
                    "id": "ACC-1", "name": "MainOne", "currency": "GBP", "balance": "500.00",
                    "transactions": [
                        # Unsynced Saver outgoing by account number
                        {"id": "tr-sav-1", "posted": ts_today, "amount": "-200.00", "description": "TO 33333333"},
                        # Unsynced Saver incoming by name
                        {"id": "tr-sav-2", "posted": ts_today, "amount": "150.00", "description": "FROM SAVER"},
                        # Paired same-day Open Banking transfer (DBIT/CRDT, no 'transfer' word)
                        {"id": "tr-pair-out", "posted": ts_today, "amount": "-100.00", "description": "OWN PAYMENT"},
                        # Paired ±1 day posting lag with VIA MOBILE cue
                        {"id": "tr-lag-out", "posted": ts_prev, "amount": "-75.00", "description": "VIA MOBILE"},
                        # Real spending that MUST NOT false-positive (including "SAVERS" store!)
                        {"id": "sp-1", "posted": ts_today, "amount": "-10.00", "description": "TESCO STORES"},
                        {"id": "sp-2", "posted": ts_today, "amount": "-25.00", "description": "SUPERDRUG SAVERS"},
                    ],
                },
                {
                    "id": "ACC-2", "name": "MainTwo", "currency": "GBP", "balance": "200.00",
                    "transactions": [
                        {"id": "tr-pair-in", "posted": ts_today, "amount": "100.00", "description": "INCOMING PAY"},
                        {"id": "tr-lag-in", "posted": ts_today, "amount": "75.00", "description": "RECEIVED"},
                    ],
                },
            ],
        })
        rep = ss.sync(client, self.db_path, lock_file=self.lock_path, backfill=True, notify_fn=self._notify)
        self.assertEqual(rep.transactions_imported, 8)

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            by_desc = {
                r["raw_description"]: (r["kind"], r["category_source"], r["review_required"])
                for r in conn.execute(
                    """SELECT t.raw_description, c.kind, t.category_source, t.review_required
                       FROM transactions t LEFT JOIN categories c USING(category_id)"""
                ).fetchall()
            }
            for transfer_desc in ("TO 33333333", "FROM SAVER", "OWN PAYMENT", "INCOMING PAY", "VIA MOBILE", "RECEIVED"):
                self.assertEqual(by_desc[transfer_desc], ("transfer", "rule", 0), msg=f"Failed for {transfer_desc}")
            # Real spending remains pending review (NOT Transfer)
            for spend_desc in ("TESCO STORES", "SUPERDRUG SAVERS"):
                self.assertNotEqual(by_desc[spend_desc][0], "transfer", msg=f"False positive for {spend_desc}")
                self.assertEqual(by_desc[spend_desc][2], 1)
            # Confirmed spending total MUST be £0.00
            spend_total = conn.execute(
                """SELECT COALESCE(SUM(CASE WHEN c.kind='spending' AND t.amount_pence<0 AND t.review_required=0 THEN -t.amount_pence ELSE 0 END), 0)
                   FROM transactions t LEFT JOIN categories c USING(category_id)"""
            ).fetchone()[0]
            self.assertEqual(spend_total, 0)


if __name__ == "__main__":
    unittest.main()
