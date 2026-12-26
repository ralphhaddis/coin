#!/usr/bin/env python3
"""End-to-end integration test suite: mock SimpleFIN HTTP -> synci_sync -> SQLite -> watcher -> live web.py HTTP."""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

import setup  # noqa: E402
import synci_sync as ss  # noqa: E402
import watcher  # noqa: E402
import web  # noqa: E402


class EndToEndBankSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "coin.sqlite"
        self.cfg_path = self.root / "synci.json"
        self.lock_path = self.root / "bank_sync.lock"
        self.inbox = self.root / "inbox"
        self.archived = self.root / "archived"
        self.rejected = self.root / "rejected"
        for d in (self.inbox, self.archived, self.rejected):
            d.mkdir(parents=True, exist_ok=True)
        setup.initialize_database(self.db_path)
        self.notifications: list[tuple[str, str]] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _notify(self, title: str, msg: str) -> None:
        self.notifications.append((title, msg))

    def _write_csv(self, name: str, rows: list[tuple[str, str, str, str, str, str, str]]) -> Path:
        path = self.inbox / name
        lines = ["Date,Type,Description,Value,Balance,Account Name,Account Number"]
        for row in rows:
            lines.append(",".join(f'"{c}"' if "," in c else c for c in row))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_full_end_to_end_pipeline_and_live_web_server(self) -> None:
        # Mock SimpleFIN HTTP server (verifies headers, injects transient 502, serves BST + malformed + gap payloads)
        state = {
            "attempt": 0,
            "requests": [],
            "payload": {"errlist": [], "accounts": []},
            "port": 0,
        }
        secret_pw = "SuperSecretE2EPw99!"

        class MockSimpleFINHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/simplefin/claim/e2e-token":
                    state["requests"].append(("POST", self.path, self.headers.get("User-Agent")))
                    body = f"http://alice:{secret_pw}@127.0.0.1:{state['port']}/simplefin".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                state["requests"].append(("GET", self.path, self.headers.get("User-Agent"), self.headers.get("Authorization")))
                expected_auth = "Basic " + base64.b64encode(f"alice:{secret_pw}".encode()).decode()
                if self.headers.get("Authorization") != expected_auth:
                    self.send_response(401)
                    self.end_headers()
                    return
                state["attempt"] += 1
                # Simulate transient Cloudflare 502 on the very first fetch!
                if state["attempt"] == 1:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(b"Bad Gateway")
                    return
                body = json.dumps(state["payload"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        sf_server = HTTPServer(("127.0.0.1", 0), MockSimpleFINHandler)
        state["port"] = sf_server.server_address[1]
        sf_thread = threading.Thread(target=sf_server.serve_forever, daemon=True)
        sf_thread.start()

        try:
            today = date.today()
            d_old_csv = today - timedelta(days=50)
            d_recent = today - timedelta(days=2)
            d_recent_ts = int(datetime(d_recent.year, d_recent.month, d_recent.day, 12, 0, tzinfo=timezone.utc).timestamp())
            d_prev_ts = int(datetime(today.year, today.month, today.day, 9, 0, tzinfo=timezone.utc).timestamp())
            # BST summer midnight: 2026-07-15T23:00:00Z MUST become 2026-07-16 in Europe/London!
            bst_ts = int(datetime(2026, 7, 15, 23, 0, tzinfo=timezone.utc).timestamp())

            # 1. Seed historical NatWest CSVs via real watcher.process_file()
            csv_path = self._write_csv("initial.csv", [
                (d_old_csv.strftime("%d %b %Y"), "POS", "OLD TESCO STORES", "-10.00", "990.00", "Account One", "601234-11111111"),
                (d_recent.strftime("%d %b %Y"), "POS", "1234 24DEC26 C , PRET A MANGER , BATH GB", "-4.50", "985.50", "Account Two", "601234-22222222"),
            ])
            with mock.patch.object(watcher, "INBOX", self.inbox), \
                 mock.patch.object(watcher, "ARCHIVED", self.archived), \
                 mock.patch.object(watcher, "REJECTED", self.rejected), \
                 mock.patch.object(watcher, "ACTIVITY", self.root / "activity.jsonl"):
                status_csv = watcher.process_file(csv_path, database=self.db_path)
            self.assertEqual(status_csv, "imported")

            # 2. Link both accounts explicitly
            ss.link_account(self.db_path, "ACC-E2E-1", "601234-11111111")
            ss.link_account(self.db_path, "ACC-E2E-2", "601234-22222222")

            # Build SynciClient pointed at our local mock server (bypassing HTTPS check solely for loopback test server)
            client = ss.SynciClient.__new__(ss.SynciClient)
            client.base_url = f"http://127.0.0.1:{state['port']}/simplefin"
            client._username = "alice"
            client._password = secret_pw
            client._auth_header = "Basic " + base64.b64encode(f"alice:{secret_pw}".encode()).decode()
            client.sleep_fn = lambda _: None

            # Verify User-Agent + 502 retry -> 200 OK + BST + trailing zeros + commas + malformed row isolation + gap detection
            state["payload"] = {
                "errlist": [],
                "accounts": [
                    # Quiet account (0 transactions initially)
                    {"id": "ACC-E2E-1", "name": "Account One", "currency": "GBP", "balance": "165.12", "transactions": []},
                    # Active account: overlaps Pret, adds comma/trailing-zero amounts, BST row, pending row, malformed row
                    {
                        "id": "ACC-E2E-2", "name": "GBP", "currency": "GBP", "balance": "-1772.63",
                        "transactions": [
                            {"id": "sf-pret", "posted": d_recent_ts, "amount": "-4.50", "description": "PRET A MANGER"},
                            {"id": "sf-groceries", "posted": d_prev_ts, "amount": "-12.5000", "description": "SAINSBURYS"},
                            {"id": "sf-salary", "posted": d_prev_ts, "amount": "1,200.00", "description": "EMPLOYER PAY"},
                            {"id": "sf-pending", "posted": 0, "pending": True, "amount": "-9.99", "description": "PENDING HOLD"},
                            {"id": "sf-bad", "posted": d_prev_ts, "amount": "not-a-number", "description": "CORRUPT ROW"},
                        ],
                    },
                    # Non-GBP account must be skipped
                    {"id": "EUR-9", "name": "Euro", "currency": "EUR", "balance": "50.00", "transactions": [
                        {"id": "eur-1", "posted": d_prev_ts, "amount": "-5.00", "description": "EURO CAFE"},
                    ]},
                ],
            }

            # 3. Dry run retries transient 502 transparently and writes nothing
            dry = ss.sync(client, self.db_path, lock_file=self.lock_path, dry_run=True, notify_fn=self._notify)
            self.assertEqual(state["attempt"], 2)  # 502 then 200
            self.assertEqual(dry.non_gbp_skipped, 1)
            self.assertEqual(dry.malformed_rows_skipped, 1)
            self.assertEqual(len(dry.matched_existing), 1)
            self.assertEqual(len(dry.would_import), 2)

            # Verify User-Agent and no credentials in URL
            get_reqs = [r for r in state["requests"] if r[0] == "GET"]
            self.assertTrue(all(r[2] == ss.USER_AGENT for r in get_reqs))
            self.assertTrue(all(secret_pw not in r[1] for r in get_reqs))

            # 4. Real sync (imports Sainsburys + Salary, backfills Pret ref, leaves Account One last_booked_date NULL)
            rep1 = ss.sync(client, self.db_path, lock_file=self.lock_path, notify_fn=self._notify)
            self.assertEqual(rep1.transactions_imported, 2)
            self.assertEqual(rep1.duplicates_skipped, 1)
            self.assertEqual(rep1.malformed_rows_skipped, 1)

            with sqlite3.connect(self.db_path) as conn:
                acct1_lbd = conn.execute(
                    "SELECT last_booked_date FROM enable_banking_accounts WHERE account_uid='synci:ACC-E2E-1'"
                ).fetchone()[0]
                self.assertIsNone(acct1_lbd)

            # 5. Quiet-account backfill test: Account One now receives an older transaction (40d ago -> gap vs d_old_csv=50d ago!),
            # and active account receives the BST row (2026-07-15T23:00Z -> 2026-07-16 Europe/London).
            d_40 = today - timedelta(days=40)
            d_40_ts = int(datetime(d_40.year, d_40.month, d_40.day, 12, 0, tzinfo=timezone.utc).timestamp())
            state["payload"]["accounts"][0]["transactions"] = [
                {"id": "sf-acct1-40", "posted": d_40_ts, "amount": "-22.00", "description": "GWR TRAIN"},
            ]
            state["payload"]["accounts"][1]["transactions"].append(
                {"id": "sf-bst", "posted": bst_ts, "amount": "-3.00", "description": "SUMMER COFFEE"},
            )
            # Normal sync (NOT forced backfill!) must STILL pull full 90d window because Account One had NULL last_booked_date
            start_calls_before = len(state["requests"])
            rep2 = ss.sync(client, self.db_path, lock_file=self.lock_path, force=True, notify_fn=self._notify)
            self.assertEqual(rep2.transactions_imported, 2)
            self.assertEqual(len(rep2.coverage_gaps), 1)
            self.assertEqual(rep2.coverage_gaps[0]["account"], "601234-11111111")
            # Confirm BST date was converted to Europe/London (2026-07-16, not 2026-07-15)
            with sqlite3.connect(self.db_path) as conn:
                bst_date = conn.execute(
                    "SELECT transaction_date FROM transactions WHERE raw_description='SUMMER COFFEE'"
                ).fetchone()[0]
                self.assertEqual(bst_date, "2026-07-16")
            self.assertGreater(len(state["requests"]), start_calls_before)

            # 6. Idempotent re-sync imports 0 new rows
            rep3 = ss.sync(client, self.db_path, lock_file=self.lock_path, backfill=True, notify_fn=self._notify)
            self.assertEqual(rep3.transactions_imported, 0)
            self.assertEqual(rep3.duplicates_skipped, 5)

            # 7. Reverse CSV import via watcher deduplicates against API-imported SAINSBURYS
            rev_csv = self._write_csv("later.csv", [
                (today.strftime("%d %b %Y"), "POS", "1234 26DEC26 C , SAINSBURYS , BATH GB", "-12.50", "973.00", "Account Two", "601234-22222222"),
            ])
            with mock.patch.object(watcher, "INBOX", self.inbox), \
                 mock.patch.object(watcher, "ARCHIVED", self.archived), \
                 mock.patch.object(watcher, "REJECTED", self.rejected), \
                 mock.patch.object(watcher, "ACTIVITY", self.root / "activity.jsonl"):
                rev_status = watcher.process_file(rev_csv, database=self.db_path)
            self.assertEqual(rev_status, "duplicate")

            # 8. Live web.py HTTP server checks + CSRF protection + zero secret leaks
            ss.save_access_url(f"https://alice:{secret_pw}@api.synci.io/simplefin", self.cfg_path)
            with mock.patch.object(web, "DATABASE", self.db_path), \
                 mock.patch.object(ss, "CONFIG_FILE", self.cfg_path), \
                 mock.patch.object(web, "INBOX", self.inbox), \
                 mock.patch.object(web, "ARCHIVED", self.archived), \
                 mock.patch.object(web, "REJECTED", self.rejected), \
                 mock.patch.object(web, "ACTIVITY", self.root / "activity.jsonl"):
                # Seed an active alert to test banner & dismissal
                with web.db() as conn:
                    import enable_banking as eb
                    eb._upsert_alert(
                        conn, alert_key="synci_provider_error", severity="warn",
                        title="Test Alert", message="Check connection",
                        now=eb._utc_now(), notify_cooldown_hours=None, notify_fn=self._notify,
                    )

                httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
                web_port = httpd.server_address[1]
                web_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                web_thread.start()
                try:
                    with mock.patch.object(web, "PORT", web_port):
                        for route in ("/", "/imports", "/review", "/bank-sync/status"):
                            with urllib.request.urlopen(f"http://127.0.0.1:{web_port}{route}", timeout=5) as resp:
                                body = resp.read().decode("utf-8")
                                self.assertEqual(resp.status, 200)
                                self.assertNotIn(secret_pw, body)
                                if route == "/imports":
                                    self.assertIn("backfill (90d)", body)
                                    self.assertIn("synci_provider_error", body)

                        # CSRF: POST without Origin MUST return 403
                        csrf_req = urllib.request.Request(f"http://127.0.0.1:{web_port}/bank-sync", data=b"", method="POST")
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(csrf_req, timeout=5)
                        self.assertEqual(ctx.exception.code, 403)

                        # Dismiss alert with valid Origin -> 200 and gone from /imports
                        dismiss_req = urllib.request.Request(
                            f"http://127.0.0.1:{web_port}/bank-sync/alerts/dismiss",
                            data=b"alert_key=synci_provider_error",
                            method="POST",
                            headers={
                                "Origin": f"http://127.0.0.1:{web_port}",
                                "Sec-Fetch-Site": "same-origin",
                                "Accept": "application/json",
                                "Content-Type": "application/x-www-form-urlencoded",
                            },
                        )
                        with urllib.request.urlopen(dismiss_req, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertTrue(json.loads(resp.read().decode())["ok"])

                        with urllib.request.urlopen(f"http://127.0.0.1:{web_port}/imports", timeout=5) as resp:
                            self.assertNotIn("data-alert-key=\"synci_provider_error\"", resp.read().decode("utf-8"))
                finally:
                    httpd.shutdown()
                    httpd.server_close()

            # Ensure zero secret leakage in sync_runs
            with sqlite3.connect(self.db_path) as conn:
                runs_dump = json.dumps(conn.execute("SELECT * FROM sync_runs").fetchall())
                self.assertNotIn(secret_pw, runs_dump)
        finally:
            sf_server.shutdown()
            sf_server.server_close()

    def test_efficiency_and_hygiene_regressions(self) -> None:
        import enable_banking as eb
        import evaluate_classifier as ec
        import review_transactions as rt

        # 1. Migration 011 indexes exist and setup.py is idempotent
        with sqlite3.connect(self.db_path) as conn:
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({
                "transactions_review_pending_idx",
                "transactions_confirmed_spend_idx",
                "training_examples_manual_idx",
            } <= indexes)
        created, applied = setup.initialize_database(self.db_path)
        self.assertFalse(created)
        self.assertEqual(applied, [])

        # 2. web.db() and eb._open_db() close SQLite connections on context exit
        with mock.patch.object(web, "DATABASE", self.db_path):
            with web.db() as conn:
                conn.execute("SELECT 1").fetchone()
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

        with eb._open_db(self.db_path) as conn2:
            conn2.execute("SELECT 1").fetchone()
        with self.assertRaises(sqlite3.ProgrammingError):
            conn2.execute("SELECT 1")

        # 3. Bulk apply_exact_training_matches preserves manual-over-imported precedence
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            groceries = conn.execute("SELECT category_id FROM categories WHERE name='Groceries'").fetchone()[0]
            retail = conn.execute("SELECT category_id FROM categories WHERE name='Retail'").fetchone()[0]
            acct_id = conn.execute("INSERT INTO accounts (account_number, account_name) VALUES ('601234-99999999', 'Main')").lastrowid
            imp_id = conn.execute("INSERT INTO imports (filename, file_sha256, row_count) VALUES ('t.csv', 'h-bulk', 1)").lastrowid
            tx_id = conn.execute(
                """INSERT INTO transactions
                       (account_id, import_id, source_row_number, transaction_date, transaction_type,
                        raw_description, amount_pence, balance_pence, category_source, review_required)
                   VALUES (?, ?, 1, '2026-12-01', 'POS', 'TESCO', -1000, 5000, 'unreviewed', 1)""",
                (acct_id, imp_id),
            ).lastrowid
            ti_id = conn.execute("INSERT INTO training_imports (filename, file_sha256, row_count) VALUES ('tr.csv', 'th-bulk', 2)").lastrowid
            conn.execute(
                """INSERT INTO training_examples
                       (training_import_id, source_row_number, transaction_date, description, description_key,
                        amount_pence, account_name, account_name_key, source_category, category_id, label_origin)
                   VALUES (?, 1, '2026-12-01', 'TESCO', 'tesco', -1000, 'Main', 'main', 'Retail', ?, 'imported')""",
                (ti_id, retail),
            )
            conn.execute(
                """INSERT INTO training_examples
                       (training_import_id, source_row_number, transaction_date, description, description_key,
                        amount_pence, account_name, account_name_key, source_category, category_id, label_origin)
                   VALUES (?, 2, '2026-12-01', 'TESCO', 'tesco', -1000, 'Main', 'main', 'Groceries', ?, 'manual')""",
                (ti_id, groceries),
            )
            conn.commit()
            matched = rt.apply_exact_training_matches(conn)
            self.assertEqual(matched, 1)
            chosen_cat = conn.execute("SELECT category_id FROM transactions WHERE transaction_id=?", (tx_id,)).fetchone()[0]
            self.assertEqual(chosen_cat, groceries)

        # 4. evaluate_classifier reads a checkpointed WAL DB cleanly without URI mode=ro error
        with mock.patch.object(sys, "argv", ["evaluate_classifier.py", "--database", str(self.db_path)]):
            rc = ec.main()
            self.assertEqual(rc, 1)  # expected "need at least 20 examples", NOT OperationalError!


if __name__ == "__main__":
    unittest.main()
