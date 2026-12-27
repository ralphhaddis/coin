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

import bank_sync_core as bsc  # noqa: E402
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
        self.assertIn("stayed under your spending target for 4 weeks", sigs2[0].fallback_body)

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
            # Comfortably below a £200 target (£56 WTD): no weekly warnings should fire.
            high_target = sa.save_settings(
                conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=False,
            )
            self.assertEqual(sa.detect_signals(conn, high_target, today=thursday), [])

            # Near the £75 target (£56 WTD = 74.7%): small_spend_frequency fires.
            near_target = sa.save_settings(
                conn, enabled=True, weekly_target_pence=7500, excluded_categories=["Rent"], use_apple_model=False,
            )
            sigs = sa.detect_signals(conn, near_target, today=thursday)
        self.assertIn("small_spend_frequency", {s.signal_type for s in sigs})

    def test_guardrails_reject_leaked_keys_jargon_and_keep_streak_deterministic(self) -> None:
        sig = sa.SpendingSignal(
            signal_type="monthly_trend_drift",
            severity=0.70,
            facts={"weeks_over": "3", "average_week": "£220", "baseline_week": "£180", "baseline_kind": "target"},
            allowed_amounts_pence={22000, 18000},
            fallback_title="Coin · High-spend run",
            fallback_body="That is 3 straight weeks over your target. Might be time for a quieter one.",
        )
        self.assertFalse(sa.validate_copy("Coin", "Top_category spending is rising.", sig))
        self.assertFalse(sa.validate_copy("Coin", "Skipping that vendor might help.", sig))
        self.assertFalse(sa.validate_copy("Coin", "Spending is above your baseline.", sig))
        self.assertFalse(sa.validate_copy("Coin", "That merchant keeps showing up.", sig))
        self.assertFalse(sa.validate_copy("Coin", "That category is high this week.", sig))
        self.assertFalse(sa.validate_copy("Coin", "Review next bill. Keep going.", sig))
        self.assertTrue(sa.validate_copy("Coin · Quiet run", "Keep everyday spending light this week.", sig))

        # Both monthly_trend_drift and positive_streak must bypass the on-device narrator.
        called = False

        def fake_narrator(_s: sa.SpendingSignal) -> tuple[str, str]:
            nonlocal called
            called = True
            return ("Coin", "Should never be used.")

        t, b, narrator = sa.narrate_signal(sig, use_apple_model=True, narrator_fn=fake_narrator)
        self.assertFalse(called)
        self.assertEqual(narrator, "deterministic")
        self.assertEqual((t, b), (sig.fallback_title, sig.fallback_body))

        streak = sa.SpendingSignal(
            signal_type="positive_streak",
            severity=0.35,
            facts={"weeks_under": "3", "baseline_kind": "target", "this_week": "£140"},
            allowed_amounts_pence={14000, 18000},
            fallback_title="Coin",
            fallback_body="3 weeks under target. Steady going.",
        )
        t2, b2, narrator2 = sa.narrate_signal(streak, use_apple_model=True, narrator_fn=fake_narrator)
        self.assertFalse(called)
        self.assertEqual(narrator2, "deterministic")
        self.assertEqual((t2, b2), (streak.fallback_title, streak.fallback_body))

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
            self.assertIn("Recurring payments", html_out)
            self.assertIn('name="excluded" value="Rent" checked', html_out)

    def test_late_evening_catchup_window_allows_2315(self) -> None:
        monday = date(2026, 12, 21)
        for wk in range(1, 6):
            self._add_tx(monday - timedelta(weeks=wk), "PUB", -3000, "Going out")
        self._add_tx(monday + timedelta(days=2), "PUB NIGHT", -18000, "Going out")
        with sqlite3.connect(self.db_path) as conn:
            sa.save_settings(conn, enabled=True, weekly_target_pence=20000, excluded_categories=["Rent"], use_apple_model=False)
        res_am = sa.evaluate_and_notify(
            self.db_path, scheduled=True, now=datetime(2026, 12, 23, 8, 15, tzinfo=timezone.utc), notify_fn=self._notify,
        )
        self.assertFalse(res_am["sent"])
        self.assertEqual(res_am["reason"], "outside_evening_window")

        res_late = sa.evaluate_and_notify(
            self.db_path, scheduled=True, now=datetime(2026, 12, 23, 23, 15, tzinfo=timezone.utc), notify_fn=self._notify,
        )
        self.assertTrue(res_late["sent"])

    def test_sparkline_tooltip_and_weekly_pace_bar(self) -> None:
        today = date(2026, 12, 24)
        self._add_tx(today - timedelta(days=1), "TESCO", -4500, "Groceries")
        self._add_tx(today - timedelta(days=1), "LANDLORD", -70000, "Rent")
        with mock.patch.object(web, "DATABASE", self.db_path):
            month_html = web.dashboard("month", today.isoformat())
            self.assertIn("<title>Monthly trend</title>", month_html)
            self.assertNotIn("week-pace", month_html)

            week_no_target = web.dashboard("week", today.isoformat())
            self.assertIn("<title>Weekly trend</title>", week_no_target)
            self.assertNotIn("week-pace", week_no_target)

            with sqlite3.connect(self.db_path) as conn:
                sa.save_settings(
                    conn, enabled=True, weekly_target_pence=10000, excluded_categories=["Rent"], use_apple_model=False,
                )
            week_with_target = web.dashboard("week", today.isoformat())
            self.assertIn("<title>Weekly trend</title>", week_with_target)
            self.assertIn("week-pace", week_with_target)
            self.assertIn("£45.00 / £100.00 weekly target", week_with_target)

            month_with_target = web.dashboard("month", today.isoformat())
            self.assertIn("<title>Monthly trend</title>", month_with_target)
            self.assertIn("week-pace", month_with_target)
            self.assertIn("£45.00 / £443.00 monthly target", month_with_target)

            year_with_target = web.dashboard("year", today.isoformat())
            self.assertNotIn("week-pace", year_with_target)

    def test_detect_recurring_payments(self) -> None:
        today = date(2026, 12, 26)
        # Consistent monthly subscription with a recent price bump (£10.99 -> £11.99)
        self._add_tx(today - timedelta(days=68), "SPOTIFY UK", -1099, "Utilities")
        self._add_tx(today - timedelta(days=38), "SPOTIFY UK", -1099, "Utilities")
        self._add_tx(today - timedelta(days=8), "SPOTIFY UK", -1199, "Utilities")
        # Irregular / variable merchant must be ignored
        self._add_tx(today - timedelta(days=65), "TESCO", -2200, "Groceries")
        self._add_tx(today - timedelta(days=52), "TESCO", -8400, "Groceries")
        self._add_tx(today - timedelta(days=5), "TESCO", -3100, "Groceries")
        with sqlite3.connect(self.db_path) as conn:
            found = sa.detect_recurring_payments(conn, today=today)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["category"], "Utilities")
        self.assertEqual(found[0]["amount_pence"], 1199)
        self.assertEqual(found[0]["delta_pence"], 100)
        self.assertEqual(found[0]["cadence"], "monthly")

    def test_maybe_create_weekly_backup(self) -> None:
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        first = bsc.maybe_create_weekly_backup(self.db_path, now=t0, keep=2)
        self.assertIsNotNone(first)
        # Within 7 days -> skipped
        self.assertIsNone(bsc.maybe_create_weekly_backup(self.db_path, now=t0 + timedelta(days=3), keep=2))
        # Simulate older mtime to force two more weekly backups and verify pruning keeps 2
        import os
        old_ts = (t0 - timedelta(days=10)).timestamp()
        os.utime(first, (old_ts, old_ts))
        second = bsc.maybe_create_weekly_backup(self.db_path, now=t0 + timedelta(days=8), keep=2)
        self.assertIsNotNone(second)
        os.utime(second, (old_ts + 100, old_ts + 100))
        third = bsc.maybe_create_weekly_backup(self.db_path, now=t0 + timedelta(days=16), keep=2)
        self.assertIsNotNone(third)
        remaining = sorted((self.db_path.parent / "backups").glob("coin.weekly-*.sqlite"))
        self.assertEqual(len(remaining), 2)


if __name__ == "__main__":
    unittest.main()
