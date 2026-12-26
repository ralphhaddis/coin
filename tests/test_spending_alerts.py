#!/usr/bin/env python3
"""Unit tests for deterministic weekly/monthly spending alerts, governor, and narrator guardrails."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import enable_banking as eb  # noqa: E402
import setup  # noqa: E402
import spending_alerts as sa  # noqa: E402
import synci_sync as ss  # noqa: E402
import web  # noqa: E402


class SpendingAlertsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "coin.sqlite"
        setup.initialize_database(self.db_path)
        self.notifications: list[tuple[str, str]] = []
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('12345678', 'Select')")
            conn.execute("INSERT INTO imports (filename, file_sha256, row_count) VALUES ('seed.csv', 'sha-seed', 0)")
            self.account_id = conn.execute("SELECT account_id FROM accounts").fetchone()[0]
            self.import_id = conn.execute("SELECT import_id FROM imports").fetchone()[0]
            self.cats = {
                row[1]: row[0]
                for row in conn.execute("SELECT category_id, name FROM categories").fetchall()
            }
            conn.commit()
        self._row_num = 1

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _notify(self, title: str, body: str) -> None:
        self.notifications.append((title, body))

    def _add_tx(self, tx_date: date, desc: str, amount_pence: int, category: str, *, review_required: int = 0) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT INTO transactions
                       (account_id, import_id, source_row_number, transaction_date, transaction_type,
                        raw_description, amount_pence, balance_pence, category_id, category_source, review_required)
                   VALUES (?, ?, ?, ?, 'DEB', ?, ?, 100000, ?, 'manual', ?)""",
                (
                    self.account_id,
                    self.import_id,
                    self._row_num,
                    tx_date.isoformat(),
                    desc,
                    amount_pence,
                    self.cats[category],
                    review_required,
                ),
            )
            self._row_num += 1
            conn.commit()

    def test_defaults_have_no_weekly_target_and_exclude_rent(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            settings = sa.get_settings(conn)
            self.assertTrue(settings["enabled"])
            self.assertIsNone(settings["weekly_target_pence"])
            self.assertEqual(settings["excluded_categories"], ["Rent"])
            self.assertTrue(settings["use_apple_model"])

            updated = sa.save_settings(
                conn,
                enabled=True,
                weekly_target_pence=20000,
                excluded_categories=["Rent", "Utilities"],
                use_apple_model=False,
            )
            self.assertEqual(updated["weekly_target_pence"], 20000)
            self.assertEqual(updated["excluded_categories"], ["Rent", "Utilities"])
            self.assertFalse(updated["use_apple_model"])

    def test_weekly_pace_excludes_rent_and_detects_category_outlier(self) -> None:
        # Reference Thursday
        thursday = date(2026, 12, 24)
        monday = thursday - timedelta(days=3)
        # Seed 8 prior weeks: £50/wk Groceries Mon, £20/wk Going out Thu, £60/wk Weekend Sat, plus £700 Rent
        for wk in range(1, 9):
            ws = monday - timedelta(weeks=wk)
            self._add_tx(ws, "TESCO STORES", -5000, "Groceries")
            self._add_tx(ws + timedelta(days=3), "LOCAL PUB", -2000, "Going out")
            self._add_tx(ws + timedelta(days=5), "WEEKEND SHOP", -6000, "Groceries")
            self._add_tx(ws, "LANDLORD RENT", -70000, "Rent")

        # Current week: Rent £700 (must be ignored), 3x Restaurant at £55 each = £165 (82.5% of £200 by Thu)
        self._add_tx(monday, "LANDLORD RENT", -70000, "Rent")
        self._add_tx(monday + timedelta(days=1), "RESTAURANT A", -5500, "Going out")
        self._add_tx(monday + timedelta(days=2), "RESTAURANT A", -5500, "Going out")
        self._add_tx(monday + timedelta(days=3), "RESTAURANT A", -5500, "Going out")

        with sqlite3.connect(self.db_path) as conn:
            settings = sa.save_settings(
                conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=False,
            )
            signals = sa.detect_signals(conn, settings, today=thursday)
        types = {s.signal_type for s in signals}
        self.assertIn("weekly_pace", types)
        self.assertIn("category_outlier", types)
        self.assertIn("repeat_merchant", types)
        # Ensure Rent did not inflate spent_wtd
        pace = next(s for s in signals if s.signal_type == "weekly_pace")
        self.assertEqual(pace.facts["spent_wtd"], "£165")

    def test_one_off_small_spend_monthly_drift_and_positive_streak(self) -> None:
        sunday = date(2026, 12, 27)
        monday = sunday - timedelta(days=6)
        # Seed 14 prior weeks: light £100/wk baseline, then 3 high weeks
        for wk in range(1, 15):
            ws = monday - timedelta(weeks=wk)
            amt = -24000 if wk <= 3 else -10000
            self._add_tx(ws, "GROCER", amt, "Groceries")

        # One-off large purchase this week (£150) + small everyday spend (£20)
        self._add_tx(monday + timedelta(days=1), "BIG ELECTRONICS", -15000, "Retail")
        self._add_tx(monday + timedelta(days=2), "CAFE", -2000, "Going out")
        with sqlite3.connect(self.db_path) as conn:
            settings = sa.save_settings(
                conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=False,
            )
            signals = sa.detect_signals(conn, settings, today=sunday)
        types = {s.signal_type for s in signals}
        self.assertIn("one_off_vs_habit", types)
        self.assertIn("monthly_trend_drift", types)

        # Now test quiet Sunday positive streak on a fresh DB
        db2 = self.root / "streak.sqlite"
        setup.initialize_database(db2)
        with sqlite3.connect(db2) as conn:
            conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('12345678', 'Select')")
            conn.execute("INSERT INTO imports (filename, file_sha256, row_count) VALUES ('s.csv', 'sha-s', 0)")
            aid = conn.execute("SELECT account_id FROM accounts").fetchone()[0]
            iid = conn.execute("SELECT import_id FROM imports").fetchone()[0]
            gid = conn.execute("SELECT category_id FROM categories WHERE name='Groceries'").fetchone()[0]
            for wk in range(0, 4):
                ws = monday - timedelta(weeks=wk)
                conn.execute(
                    """INSERT INTO transactions (account_id, import_id, source_row_number, transaction_date, transaction_type,
                           raw_description, amount_pence, balance_pence, category_id, category_source, review_required)
                       VALUES (?, ?, ?, ?, 'DEB', 'SHOP', -12000, 1000, ?, 'manual', 0)""",
                    (aid, iid, wk + 1, ws.isoformat(), gid),
                )
            conn.commit()
            settings2 = sa.save_settings(
                conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=False,
            )
            sigs2 = sa.detect_signals(conn, settings2, today=sunday)
        self.assertEqual([s.signal_type for s in sigs2], ["positive_streak"])
        self.assertIn("4 weeks under target", sigs2[0].fallback_body)

    def test_small_spend_frequency_detector(self) -> None:
        thursday = date(2026, 12, 24)
        monday = thursday - timedelta(days=3)
        for wk in range(1, 9):
            ws = monday - timedelta(weeks=wk)
            self._add_tx(ws, "WEEKLY SHOP", -8000, "Groceries")
            self._add_tx(ws + timedelta(days=1), "COFFEE", -400, "Going out")
        for i in range(7):
            self._add_tx(monday + timedelta(days=i % 4), f"SNACK {i}", -800, "Going out")
        with sqlite3.connect(self.db_path) as conn:
            settings = sa.get_settings(conn)
            sigs = sa.detect_signals(conn, settings, today=thursday)
        self.assertIn("small_spend_frequency", {s.signal_type for s in sigs})

    def test_anti_nag_governor_and_narrator_fidelity_guardrail(self) -> None:
        monday = date(2026, 12, 21)
        for wk in range(1, 6):
            self._add_tx(monday - timedelta(weeks=wk), "PUB", -3000, "Going out")
        self._add_tx(monday + timedelta(days=2), "PUB NIGHT", -18000, "Going out")
        with sqlite3.connect(self.db_path) as conn:
            sa.save_settings(conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=True)

        # Morning scheduled run must stay silent
        morning = datetime(2026, 12, 23, 8, 15, tzinfo=timezone.utc)
        res_am = sa.evaluate_and_notify(self.db_path, scheduled=True, now=morning, notify_fn=self._notify)
        self.assertFalse(res_am["sent"])
        self.assertEqual(res_am["reason"], "outside_evening_window")

        # Evening run with hallucinated £ amount MUST fall back to deterministic copy
        evening = datetime(2026, 12, 23, 19, 10, tzinfo=timezone.utc)
        res_bad = sa.evaluate_and_notify(
            self.db_path, scheduled=True, now=evening, notify_fn=self._notify,
            narrator_fn=lambda _s: ("Coin", "You spent £999 this week."),
        )
        self.assertTrue(res_bad["sent"])
        self.assertEqual(res_bad["notification"]["narrator"], "deterministic")
        self.assertEqual(len(self.notifications), 1)

        # Second run 24h later MUST respect 48h cooldown
        res_cool = sa.evaluate_and_notify(self.db_path, scheduled=True, now=evening + timedelta(hours=24), notify_fn=self._notify)
        self.assertFalse(res_cool["sent"])
        self.assertEqual(res_cool["reason"], "cooldown_active")

        # Third run 50h later with valid copy uses apple_on_device
        later = evening + timedelta(hours=50)
        res_ok = sa.evaluate_and_notify(
            self.db_path, scheduled=True, now=later, notify_fn=self._notify,
            narrator_fn=lambda s: ("Coin", f"At {next(v for v in s.facts.values() if v.startswith('£'))} so far this week."),
        )
        self.assertTrue(res_ok["sent"])
        self.assertEqual(res_ok["notification"]["narrator"], "apple_on_device")

        # Third alert in same ISO week MUST hit weekly cap of 2 (keep inside 18:00-22:00 evening window)
        cap_time = datetime(2026, 12, 27, 21, 15, tzinfo=timezone.utc)
        res_cap = sa.evaluate_and_notify(self.db_path, scheduled=True, now=cap_time, notify_fn=self._notify)
        self.assertFalse(res_cap["sent"])
        self.assertEqual(res_cap["reason"], "weekly_cap_reached")

    def test_unreviewed_guard_suppresses_scheduled_alert(self) -> None:
        monday = date(2026, 12, 21)
        self._add_tx(monday, "SHOP", -5000, "Groceries")
        self._add_tx(monday, "MYSTERY CHARGE", -15000, "Uncategorised", review_required=1)
        with sqlite3.connect(self.db_path) as conn:
            sa.save_settings(conn, enabled=True, weekly_target_pence=10000, excluded_categories=["Rent"], use_apple_model=False)
        evening = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)
        res = sa.evaluate_and_notify(self.db_path, scheduled=True, now=evening, notify_fn=self._notify)
        self.assertFalse(res["sent"])
        self.assertEqual(res["reason"], "too_many_unreviewed")

    def test_tools_page_renders_spending_alerts_panel(self) -> None:
        with mock.patch.object(web, "DATABASE", self.db_path), \
             mock.patch.object(eb, "STATE_FILE", self.root / "no-eb.json"), \
             mock.patch.object(ss, "CONFIG_FILE", self.root / "no-synci.json"):
            html_out = web.tools_page()
            self.assertIn("Spending alerts", html_out)
            self.assertIn("Weekly target (£)", html_out)
            self.assertIn("Preview this week", html_out)
            self.assertIn('name="excluded" value="Rent" checked', html_out)


if __name__ == "__main__":
    unittest.main()
