#!/usr/bin/env python3
"""Comprehensive unit tests for Enable Banking sync, deduplication, alerting, WAL, and web UI."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

import enable_banking as eb  # noqa: E402
import import_natwest as nw  # noqa: E402
import setup  # noqa: E402
import web  # noqa: E402


class FakeClient:
    def __init__(self, pages_by_account: dict[str, list[dict]] | None = None, errors: dict[str, Exception] | None = None):
        self.pages_by_account = pages_by_account or {}
        self.errors = errors or {}
        self.calls: list[str] = []

    def request(self, method: str, path: str, payload: dict | None = None, *, retry_offline: bool = True) -> dict:
        self.calls.append(f"{method} {path}")
        for uid, exc in self.errors.items():
            if f"/accounts/{uid}/" in path:
                raise exc
        for uid, pages in self.pages_by_account.items():
            if f"/accounts/{uid}/" in path:
                if "continuation_key=" in path:
                    key = path.split("continuation_key=", 1)[1].split("&", 1)[0]
                    idx = int(key) if key.isdigit() else 1
                    return pages[idx] if idx < len(pages) else {"transactions": []}
                return pages[0]
        return {"transactions": []}


class EnableBankingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "test.sqlite"
        self.state_path = self.root / "enable_banking_state.json"
        self.lock_path = self.root / "enable_banking.lock"
        self.notifications: list[tuple[str, str]] = []
        setup.initialize_database(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_state(self, accounts: list[dict], *, days_valid: int = 80) -> None:
        valid_until = (datetime.now(timezone.utc) + timedelta(days=days_valid)).isoformat(timespec="seconds")
        eb.save_state({"session_id": "sess-1", "valid_until": valid_until, "accounts": accounts}, self.state_path)

    def _notify(self, title: str, message: str) -> None:
        self.notifications.append((title, message))

    def _seed_training_examples(self, count: int = 24) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            cur = conn.execute(
                "INSERT INTO training_imports (filename, file_sha256, row_count) VALUES ('seed.csv', 'seed-hash', ?)",
                (count,),
            )
            ti_id = cur.lastrowid
            groceries = conn.execute("SELECT category_id FROM categories WHERE name='Groceries'").fetchone()[0]
            transport = conn.execute("SELECT category_id FROM categories WHERE name='Transport'").fetchone()[0]
            for i in range(count):
                is_g = i % 2 == 0
                desc = f"TESCO STORES {i}" if is_g else f"GWR RAIL {i}"
                cat_id = groceries if is_g else transport
                amt = -1500 if is_g else -2400
                conn.execute(
                    """INSERT INTO training_examples
                           (training_import_id, source_row_number, transaction_date, description,
                            description_key, amount_pence, account_name, account_name_key,
                            source_category, category_id, label_origin)
                       VALUES (?, ?, ?, ?, ?, ?, 'Select', 'select', ?, ?, 'manual')""",
                    (ti_id, i + 1, f"2026-10-{(i % 28) + 1:02d}", desc, desc.lower(), amt,
                     "Groceries" if is_g else "Transport", cat_id),
                )
            conn.commit()

    def _insert_csv_row(self, *, acct_num: str, acct_name: str, tx_date: str, desc: str, amt: int, bal: int, tx_type: str = "POS") -> int:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "INSERT OR IGNORE INTO accounts (account_number, account_name) VALUES (?, ?)",
                (acct_num, acct_name),
            )
            acct_id = conn.execute("SELECT account_id FROM accounts WHERE account_number=?", (acct_num,)).fetchone()[0]
            imp_row = conn.execute("SELECT import_id FROM imports WHERE file_sha256='csv-seed'").fetchone()
            if imp_row is None:
                imp_id = conn.execute("INSERT INTO imports (filename, file_sha256, row_count) VALUES ('stmt.csv', 'csv-seed', 1)").lastrowid
            else:
                imp_id = imp_row[0]
            next_row = (conn.execute("SELECT COALESCE(MAX(source_row_number),0) FROM transactions WHERE import_id=?", (imp_id,)).fetchone()[0]) + 1
            tx_id = conn.execute(
                """INSERT INTO transactions
                       (account_id, import_id, source_row_number, transaction_date, transaction_type,
                        raw_description, amount_pence, balance_pence, category_source, review_required)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unreviewed', 1)""",
                (acct_id, imp_id, next_row, tx_date, tx_type, desc, amt, bal),
            ).lastrowid
            conn.commit()
            return int(tx_id)

    def test_migration_010_and_wal_mode(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"enable_banking_accounts", "enable_banking_entry_refs", "sync_runs", "sync_alerts"} <= tables)
        # Re-running initialize_database is idempotent
        created, applied = setup.initialize_database(self.db_path)
        self.assertFalse(created)
        self.assertEqual(applied, [])

    def test_canonical_uk_account_number(self) -> None:
        self.assertEqual(nw.canonical_uk_account_number("'601234-12345678"), "12345678")
        self.assertEqual(nw.canonical_uk_account_number("60-12-34 12345678"), "12345678")
        self.assertEqual(nw.canonical_uk_account_number("60123412345678"), "12345678")
        self.assertEqual(nw.canonical_uk_account_number("GB29NWBK60123412345678"), "12345678")
        self.assertIsNone(nw.canonical_uk_account_number("eb:abc123"))

    def test_description_for_dbit_crdt_and_null_fields(self) -> None:
        dbit_row = {
            "status": "BOOK",
            "credit_debit_indicator": "DBIT",
            "remittance_information": [],
            "debtor": {"name": "Ralph"},
            "creditor": {"name": "Coffee Shop"},
            "transaction_amount": {"amount": "3.50", "currency": "GBP"},
            "booking_date": date.today().isoformat(),
            "bank_transaction_code": None,
            "balance_after_transaction": None,
            "entry_reference": "ref-1",
        }
        crdt_row = {
            "status": "BOOK",
            "credit_debit_indicator": "CRDT",
            "remittance_information": None,
            "debtor": {"name": "Employer Ltd"},
            "creditor": {"name": "Ralph"},
            "transaction_amount": {"amount": "100.00", "currency": "GBP"},
            "booking_date": date.today().isoformat(),
            "bank_transaction_code": None,
            "balance_after_transaction": None,
            "entry_reference": "ref-2",
        }
        eur_row = {
            "status": "BOOK",
            "credit_debit_indicator": "DBIT",
            "remittance_information": ["PARIS HOTEL"],
            "transaction_amount": {"amount": "50.00", "currency": "EUR"},
            "booking_date": date.today().isoformat(),
            "entry_reference": "ref-eur",
        }
        self.assertEqual(eb.description_for(dbit_row), "Coffee Shop")
        self.assertEqual(eb.description_for(crdt_row), "Employer Ltd")
        parsed, non_gbp = eb._parse_booked_rows(
            [dbit_row, crdt_row, eur_row],
            account_key="k1", account_number="12345678", account_name="Select",
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(non_gbp, 1)
        self.assertEqual(parsed[0][0].amount_pence, -350)
        self.assertIsNone(parsed[0][0].balance_pence)
        self.assertEqual(parsed[1][0].amount_pence, 10000)

    def test_pagination_cycle_guard(self) -> None:
        client = FakeClient(pages_by_account={
            "acct-1": [
                {"transactions": [], "continuation_key": "0"},
            ]
        })
        with self.assertRaises(eb.EnableBankingError) as ctx:
            eb.fetch_transactions(client, "acct-1", date.today() - timedelta(days=7))
        self.assertIn("repeated", str(ctx.exception))

    def test_sync_fresh_db_handles_no_training_data_and_row_factory(self) -> None:
        today = date.today().isoformat()
        account = {"uid": "uid-1", "name": "Current", "account_id": {"iban": "GB29NWBK60123412345678"}}
        self._write_state([account])
        client = FakeClient(pages_by_account={
            "uid-1": [{"transactions": [{
                "status": "BOOK",
                "credit_debit_indicator": "DBIT",
                "remittance_information": ["PRET A MANGER"],
                "transaction_amount": {"amount": "4.20", "currency": "GBP"},
                "booking_date": today,
                "entry_reference": "eb-ref-100",
            }]}]
        })
        # Fresh DB (<20 training examples) must not crash with TrainingDataUnavailableError
        report = eb.sync(client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, notify_fn=self._notify)
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.transactions_imported, 1)

        # Now seed >=20 training examples and sync another row -> must not crash with row_factory TypeError
        self._seed_training_examples(24)
        client2 = FakeClient(pages_by_account={
            "uid-1": [{"transactions": [
                {
                    "status": "BOOK",
                    "credit_debit_indicator": "DBIT",
                    "remittance_information": ["PRET A MANGER"],
                    "transaction_amount": {"amount": "4.20", "currency": "GBP"},
                    "booking_date": today,
                    "entry_reference": "eb-ref-100",
                },
                {
                    "status": "BOOK",
                    "credit_debit_indicator": "DBIT",
                    "remittance_information": ["TESCO STORES 1234"],
                    "transaction_amount": {"amount": "18.50", "currency": "GBP"},
                    "booking_date": today,
                    "entry_reference": "eb-ref-101",
                },
            ]}]
        })
        report2 = eb.sync(
            client2, self.db_path, state_file=self.state_path, lock_file=self.lock_path,
            force=True, notify_fn=self._notify,
        )
        self.assertEqual(report2.status, "ok")
        self.assertEqual(report2.transactions_imported, 1)
        self.assertEqual(report2.duplicates_skipped, 1)

    def test_four_tier_deduplication_and_account_name_preservation(self) -> None:
        today = date.today()
        d0 = today.isoformat()
        d_prev = (today - timedelta(days=1)).isoformat()

        # Existing CSV account with NatWest quoted sortcode-account format and custom name
        csv_tesco = self._insert_csv_row(
            acct_num="'601234-12345678", acct_name="My Select CSV",
            tx_date=d0, desc="1234 21DEC26 C , TESCO STORES 4321 , BATH GB", amt=-1250, bal=50000,
        )
        # Two identical same-day coffees: only ONE exists in CSV, so the second API coffee must import!
        csv_coffee = self._insert_csv_row(
            acct_num="'601234-12345678", acct_name="My Select CSV",
            tx_date=d_prev, desc="COSTA COFFEE", amt=-380, bal=49620,
        )

        account = {"uid": "uid-nw", "name": "NatWest OB Label", "account_id": {"iban": "GB29NWBK60123412345678"}}
        self._write_state([account])
        client = FakeClient(pages_by_account={
            "uid-nw": [{"transactions": [
                # Matches CSV Tesco with ±1 day shift and different description punctuation
                {
                    "status": "BOOK", "credit_debit_indicator": "DBIT",
                    "remittance_information": ["TESCO STORES"],
                    "transaction_amount": {"amount": "12.50", "currency": "GBP"},
                    "booking_date": d_prev, "entry_reference": "ref-tesco",
                },
                # Matches CSV Costa Coffee #1
                {
                    "status": "BOOK", "credit_debit_indicator": "DBIT",
                    "remittance_information": ["COSTA COFFEE"],
                    "transaction_amount": {"amount": "3.80", "currency": "GBP"},
                    "booking_date": d_prev, "entry_reference": "ref-coffee-1",
                },
                # Second identical same-day coffee -> MUST be imported!
                {
                    "status": "BOOK", "credit_debit_indicator": "DBIT",
                    "remittance_information": ["COSTA COFFEE"],
                    "transaction_amount": {"amount": "3.80", "currency": "GBP"},
                    "booking_date": d_prev, "entry_reference": "ref-coffee-2",
                },
            ]}]
        })

        # First verify --dry-run writes nothing
        dry = eb.sync(
            client, self.db_path, state_file=self.state_path, lock_file=self.lock_path,
            dry_run=True, notify_fn=self._notify,
        )
        self.assertEqual(len(dry.matched_existing), 2)
        self.assertEqual(len(dry.would_import), 1)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 2)

        # Real sync
        report = eb.sync(
            client, self.db_path, state_file=self.state_path, lock_file=self.lock_path,
            notify_fn=self._notify,
        )
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.duplicates_skipped, 2)
        self.assertEqual(report.transactions_imported, 1)

        with sqlite3.connect(self.db_path) as conn:
            # Must NOT create a duplicate account row or clobber CSV account_name!
            accts = conn.execute("SELECT account_number, account_name FROM accounts").fetchall()
            self.assertEqual(accts, [("'601234-12345678", "My Select CSV")])
            # Backfilled entry refs must point to the existing CSV transaction IDs
            refs = {r[0]: r[1] for r in conn.execute("SELECT entry_reference, transaction_id FROM enable_banking_entry_refs")}
            self.assertEqual(refs["ref-tesco"], csv_tesco)
            self.assertEqual(refs["ref-coffee-1"], csv_coffee)
            self.assertIn("ref-coffee-2", refs)

            # Tier 4 reverse CSV dedup: dropping a CSV containing the newly imported API coffee (balance_pence IS NULL)
            incoming_csv = [
                nw.Transaction(1, d_prev, "POS", "1234 25DEC26 C , COSTA COFFEE , BATH GB", -380, 49240, "My Select CSV", "'601234-12345678"),
                nw.Transaction(2, d_prev, "POS", "1234 25DEC26 C , COSTA COFFEE , BATH GB", -380, 48860, "My Select CSV", "'601234-12345678"),
            ]
            retained, skipped = nw.remove_already_imported_rows(conn, incoming_csv)
            self.assertEqual(skipped, 1)
            self.assertEqual(len(retained), 1)

    def test_alerts_offline_rate_limit_expiry_and_autoresolve(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        # Consent expiring in 6 days -> milestone 7d fires once
        valid_until = (now + timedelta(days=6, hours=12)).isoformat(timespec="seconds")
        eb.save_state({"session_id": "s", "valid_until": valid_until, "accounts": [{"uid": "u1", "name": "A1"}]}, self.state_path)

        # Offline #1 and #2 suppressed
        offline_client = FakeClient(errors={"u1": eb.EnableBankingError("dns down", code="offline")})
        eb.sync(offline_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now, notify_fn=self._notify)
        eb.sync(offline_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=1), notify_fn=self._notify)
        self.assertEqual(sum(1 for t, _ in self.notifications if "unreachable" in t), 0)
        self.assertEqual(sum(1 for t, _ in self.notifications if "expires in" in t), 1)

        # Offline #3 triggers notification
        eb.sync(offline_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=2), notify_fn=self._notify)
        self.assertEqual(sum(1 for t, _ in self.notifications if "unreachable" in t), 1)

        # Success auto-resolves sync_offline alert
        ok_client = FakeClient(pages_by_account={"u1": [{"transactions": []}]})
        eb.sync(ok_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=3), notify_fn=self._notify)
        status = eb.get_sync_status(self.db_path, self.state_path)
        active_keys = {a["alert_key"] for a in status["active_alerts"]}
        self.assertNotIn("sync_offline", active_keys)
        self.assertIn("consent_expiring_7d", active_keys)

        # HTTP 429 records retry_after_utc
        rl_client = FakeClient(errors={"u1": eb.EnableBankingError("429", code="rate_limited", retry_after_seconds=7200)})
        eb.sync(rl_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=4), notify_fn=self._notify)
        with sqlite3.connect(self.db_path) as conn:
            retry_after = conn.execute("SELECT retry_after_utc FROM enable_banking_accounts WHERE account_uid='u1'").fetchone()[0]
        self.assertIsNotNone(retry_after)

        # HTTP 401 raises consent_expired immediately
        auth_client = FakeClient(errors={"u1": eb.EnableBankingError("revoked", code="auth_expired")})
        eb.sync(auth_client, self.db_path, state_file=self.state_path, lock_file=self.lock_path, force=True, now=now + timedelta(hours=5), notify_fn=self._notify)
        status2 = eb.get_sync_status(self.db_path, self.state_path)
        self.assertIn("consent_expired", {a["alert_key"] for a in status2["active_alerts"]})

    def test_web_ui_renders_bank_panel_alert_banner_and_review_cache_invalidates(self) -> None:
        self._write_state([{"uid": "u1", "name": "Select"}])
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(eb, "STATE_FILE", self.state_path), \
             mock.patch.object(web.synci_sync, "CONFIG_FILE", self.root / "no-synci.json"):
            # Insert an active alert
            with web.db() as conn:
                eb._upsert_alert(
                    conn, alert_key="consent_expiring_7d", severity="warn",
                    title="Coin: NatWest consent expires in 6d",
                    message="Renew soon", now=eb._utc_now(),
                    notify_cooldown_hours=None, notify_fn=self._notify,
                )
            html_out = web.imports_page()
            self.assertIn("<h2>Bank sync</h2>", html_out)
            self.assertIn('data-bank-provider="Enable Banking"', html_out)
            self.assertIn("consent_expiring_7d", html_out)
            self.assertIn("bank-indicator", html_out)
            tools_out = web.tools_page()
            self.assertNotIn(">back<", tools_out.casefold())

            eb.dismiss_alert(self.db_path, "consent_expiring_7d")
            snap = web._bank_sync_snapshot(bypass_cache=True)
            self.assertEqual(snap["active_alerts"], [])

            # Verify /review cache signature changes on WAL transaction insert
            with web.db() as conn:
                sig1 = web._review_cache_signature(conn)
            self._insert_csv_row(
                acct_num="12345678", acct_name="Select",
                tx_date=date.today().isoformat(), desc="NEW WAL TX", amt=-500, bal=1000,
            )
            with web.db() as conn:
                sig2 = web._review_cache_signature(conn)
            self.assertNotEqual(sig1, sig2)

    def test_dashboard_renders_category_exclusion_controls(self) -> None:
        today_str = date.today().isoformat()
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(eb, "STATE_FILE", self.root / "no-eb.json"), \
             mock.patch.object(web.synci_sync, "CONFIG_FILE", self.root / "no-synci.json"):
            self._insert_csv_row(
                acct_num="12345678", acct_name="Select",
                tx_date=today_str, desc="LANDLORD RENT", amt=-85000, bal=100000,
            )
            self._insert_csv_row(
                acct_num="12345678", acct_name="Select",
                tx_date=today_str, desc="TESCO STORES", amt=-4500, bal=95500,
            )
            with web.db() as conn:
                rent_id = conn.execute("SELECT category_id FROM categories WHERE name='Rent'").fetchone()[0]
                groc_id = conn.execute("SELECT category_id FROM categories WHERE name='Groceries'").fetchone()[0]
                conn.execute(
                    "UPDATE transactions SET category_id=?, review_required=0 WHERE raw_description='LANDLORD RENT'",
                    (rent_id,),
                )
                conn.execute(
                    "UPDATE transactions SET category_id=?, review_required=0 WHERE raw_description='TESCO STORES'",
                    (groc_id,),
                )
            html_out = web.dashboard("month", today_str)
            self.assertIn('data-total-spending-value data-base-total-pence="89500"', html_out)
            self.assertIn("£895.00", html_out)
            self.assertIn('data-category-name="Rent" data-category-total-pence="85000"', html_out)
            self.assertIn('data-category-name="Groceries" data-category-total-pence="4500"', html_out)
            self.assertIn("data-category-toggle", html_out)
            self.assertIn('aria-label="Exclude Rent from total"', html_out)
            self.assertIn("data-total-spending-label", html_out)
            self.assertIn("data-nav-indicator", html_out)
            self.assertNotIn("data-excluded-summary", html_out)
            self.assertIn("data-bar-fill", html_out)

    def test_overview_links_to_date_filtered_review(self) -> None:
        today = date.today()
        today_str = today.isoformat()
        last_month_end = today.replace(day=1) - timedelta(days=1)
        last_month_str = last_month_end.isoformat()
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(eb, "STATE_FILE", self.root / "no-eb.json"), \
             mock.patch.object(web.synci_sync, "CONFIG_FILE", self.root / "no-synci.json"):
            self._insert_csv_row(
                acct_num="12345678", acct_name="Select",
                tx_date=today_str, desc="THIS MONTH PENDING", amt=-1200, bal=100000,
            )
            self._insert_csv_row(
                acct_num="12345678", acct_name="Select",
                tx_date=last_month_str, desc="LAST MONTH PENDING", amt=-2300, bal=97700,
            )
            overview_html = web.dashboard("month", today_str)
            self.assertIn(f'href="/review?period=month&amp;date={today_str}" data-spa-link>1</a>', overview_html)

            filtered_html = web.review_page(period="month", anchor_text=today_str)
            self.assertIn("THIS MONTH PENDING", filtered_html)
            self.assertNotIn("LAST MONTH PENDING", filtered_html)
            self.assertIn(today.strftime("%B %Y"), filtered_html)
            self.assertIn("Show all (2)", filtered_html)

            all_html = web.review_page()
            self.assertIn("THIS MONTH PENDING", all_html)
            self.assertIn("LAST MONTH PENDING", all_html)
            self.assertNotIn("Show all (", all_html)

    def test_auto_approve_sparkline_cache_bust_and_transactions_date_filter(self) -> None:
        today = date.today()
        today_str = today.isoformat()
        last_month_str = (today.replace(day=1) - timedelta(days=1)).isoformat()
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(eb, "STATE_FILE", self.root / "no-eb.json"), \
             mock.patch.object(web.synci_sync, "CONFIG_FILE", self.root / "no-synci.json"):
            with web.db() as conn:
                groc_id = conn.execute("SELECT category_id FROM categories WHERE name='Groceries'").fetchone()[0]
                util_id = conn.execute("SELECT category_id FROM categories WHERE name='Utilities'").fetchone()[0]

            # commit_import auto-approves >= 0.90 and leaves < 0.90 pending
            tx_hi = nw.Transaction(1, today_str, "DEB", "HIGH CONF STORE", -1500, 90000, "Select", "12345678")
            tx_lo = nw.Transaction(2, last_month_str, "DEB", "LOW CONF SHOP", -2200, 87800, "Select", "12345678")
            nw.commit_import(
                self.root / "conf.csv", self.db_path, [tx_hi, tx_lo], "sha-conf-1",
                suggestions={1: (groc_id, 0.94), 2: (util_id, 0.61)},
                model_name="test-model",
            )
            with web.db() as conn:
                hi_row = conn.execute("SELECT review_required, category_source FROM transactions WHERE raw_description='HIGH CONF STORE'").fetchone()
                lo_row = conn.execute("SELECT review_required, category_source FROM transactions WHERE raw_description='LOW CONF SHOP'").fetchone()
                self.assertEqual((hi_row[0], hi_row[1]), (0, "model"))
                self.assertEqual((lo_row[0], lo_row[1]), (1, "model"))

                # Retroactive helper promotes newly elevated >= 0.90 rows only
                conn.execute("UPDATE transactions SET classification_confidence=0.92 WHERE raw_description='LOW CONF SHOP'")
                self.assertEqual(nw.apply_high_confidence_model_matches(conn), 1)
                self.assertEqual(
                    conn.execute("SELECT review_required FROM transactions WHERE raw_description='LOW CONF SHOP'").fetchone()[0],
                    0,
                )

            # Overview renders minimal sparkline and cache-busted static asset URLs
            ov_html = web.dashboard("month", today_str)
            self.assertIn("spend-sparkline", ov_html)
            self.assertIn("data-trend-series=", ov_html)
            self.assertIn("/style.css?v=", ov_html)
            self.assertIn("/app.js?v=", ov_html)
            self.assertIn("/app-icon.png?v=", ov_html)

            # /transactions filters by from/to date range
            tx_html = web.transaction_page({"from": [today_str], "to": [today_str]})
            self.assertIn("HIGH CONF STORE", tx_html)
            self.assertNotIn("LOW CONF SHOP", tx_html)
            self.assertIn(f'name="from" value="{today_str}"', tx_html)


if __name__ == "__main__":
    unittest.main()
