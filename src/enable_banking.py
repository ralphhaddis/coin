#!/usr/bin/env python3
"""Connect a personal NatWest account through Enable Banking and import transactions safely."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import bank_sync_core as bsc
from import_natwest import Transaction, canonical_uk_account_number


ROOT = bsc.ROOT
DATABASE = bsc.DEFAULT_DATABASE
STATE_FILE = ROOT / "data" / "enable_banking_state.json"
LOCK_FILE = ROOT / "data" / "enable_banking.lock"
CONFIG_FILE = Path.home() / ".config" / "coin" / "enable-banking.json"
KEYCHAIN_SERVICE = "coin.enable-banking"
LOCAL_CALLBACK = ("127.0.0.1", 8766)
API_ROOT = "https://api.enablebanking.com"
MAX_PAGES = 50
MAX_LOOKBACK_DAYS = 89
INCREMENTAL_OVERLAP_DAYS = 7
COOLDOWN_HOURS = 6
WAKE_BACKOFF_SECONDS = (5.0, 15.0, 45.0)
CONSENT_MILESTONES_DAYS = (14, 7, 3, 1)


class EnableBankingError(bsc.BankSyncError):
    pass


SyncReport = bsc.SyncReport

# Backward-compatible aliases imported by tests / legacy callers.
_utc_now = bsc.utc_now
_iso_utc = bsc.iso_utc
_parse_iso_dt = bsc.parse_iso_dt
_parse_iso_date = bsc.parse_iso_date
_sanitize_error = bsc.redact_secrets
_parse_retry_after = bsc.parse_retry_after
_is_dns_or_network_error = bsc.is_dns_or_network_error
_ensure_sync_tables = bsc.ensure_sync_tables
_open_db = bsc.open_db
_send_macos_notification = bsc.send_macos_notification
_upsert_alert = bsc.upsert_alert
_resolve_alerts = bsc.resolve_alerts
_match_existing_csv_rows = bsc.match_existing_csv_rows
_record_sync_run = bsc.record_sync_run


def dismiss_alert(database: Path, alert_key: str) -> None:
    bsc.dismiss_alert(database, alert_key, error_cls=EnableBankingError)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _validate_private_file(path: Path, label: str) -> Path:
    return bsc.validate_private_file(path, label, error_cls=EnableBankingError)


def _keychain_get(account: str) -> str | None:
    return bsc.keychain_get(KEYCHAIN_SERVICE, account)


def application_config() -> tuple[str, Path | None, str | None]:
    """Return (app_id, key_path, key_pem_text). Checks env, config JSON, then macOS Keychain."""
    app_id = os.environ.get("COIN_ENABLE_BANKING_APP_ID", "").strip()
    key_text = os.environ.get("COIN_ENABLE_BANKING_PRIVATE_KEY", "").strip()
    if app_id and key_text:
        return app_id, _validate_private_file(Path(key_text), "Private key file"), None

    if CONFIG_FILE.exists() or CONFIG_FILE.is_symlink():
        safe_cfg = _validate_private_file(CONFIG_FILE, "Enable Banking config file")
        try:
            cfg = json.loads(safe_cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EnableBankingError(f"Could not read {safe_cfg}: {exc}", code="config_error") from exc
        if isinstance(cfg, dict):
            app_id = app_id or str(cfg.get("app_id") or "").strip()
            cfg_key_path = str(cfg.get("private_key_path") or "").strip()
            if app_id and cfg_key_path:
                return app_id, _validate_private_file(Path(cfg_key_path), "Private key file"), None

    if not app_id:
        app_id = _keychain_get("app_id") or ""
    if app_id:
        if key_text:
            return app_id, _validate_private_file(Path(key_text), "Private key file"), None
        pem_text = _keychain_get("private_key_pem")
        if pem_text:
            return app_id, None, pem_text

    raise EnableBankingError(
        "Enable Banking credentials not configured. Set COIN_ENABLE_BANKING_APP_ID and "
        "COIN_ENABLE_BANKING_PRIVATE_KEY, create ~/.config/coin/enable-banking.json "
        f"(chmod 600), or save entries in macOS Keychain under service '{KEYCHAIN_SERVICE}'.",
        code="config_error",
    )


def _openssl_binary() -> str:
    if os.path.isfile("/usr/bin/openssl"):
        return "/usr/bin/openssl"
    found = shutil.which("openssl")
    if not found:
        raise EnableBankingError("OpenSSL binary not found.", code="config_error")
    return found


def jwt_for(app_id: str, key_path: Path | None, key_pem_text: str | None = None) -> str:
    now = int(_utc_now().timestamp())
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT", "kid": app_id}, separators=(",", ":")).encode())
    claims = b64url(json.dumps({
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": now,
        "exp": now + 300,
    }, separators=(",", ":")).encode())
    unsigned = f"{header}.{claims}"

    temp_key_path: Path | None = None
    sign_path = key_path
    try:
        if sign_path is None:
            if not key_pem_text:
                raise EnableBankingError("No RS256 private key available.", code="config_error")
            fd, tmp_name = tempfile.mkstemp(prefix="coin-eb-key-", suffix=".pem")
            temp_key_path = Path(tmp_name)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(key_pem_text if key_pem_text.endswith("\n") else key_pem_text + "\n")
            sign_path = temp_key_path

        result = subprocess.run(
            [_openssl_binary(), "dgst", "-sha256", "-sign", str(sign_path)],
            input=unsigned.encode("ascii"),
            capture_output=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            detail = _sanitize_error(exc.stderr.decode(errors="replace"))
        else:
            detail = _sanitize_error(str(exc))
        raise EnableBankingError(f"Could not sign Enable Banking request with OpenSSL: {detail}", code="config_error") from exc
    finally:
        if temp_key_path is not None:
            try:
                temp_key_path.unlink(missing_ok=True)
            except OSError:
                pass
    return f"{unsigned}.{b64url(result.stdout)}"


class Client:
    def __init__(
        self,
        app_id: str,
        key_path: Path | None,
        key_pem_text: str | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.app_id = app_id
        self.key_path = key_path
        self.key_pem_text = key_pem_text
        self.sleep_fn = sleep_fn

    def request(self, method: str, path: str, payload: dict | None = None, *, retry_offline: bool = True) -> dict:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        attempts = (1 + len(WAKE_BACKOFF_SECONDS)) if retry_offline else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            request = urllib.request.Request(
                API_ROOT + path,
                data=body,
                method=method,
                headers={
                    "Authorization": f"Bearer {jwt_for(self.app_id, self.key_path, self.key_pem_text)}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    raw = response.read().decode("utf-8")
                    data = json.loads(raw)
                    return data if isinstance(data, dict) else {"data": data}
            except urllib.error.HTTPError as exc:
                detail = _sanitize_error(exc.read().decode("utf-8", errors="replace"))
                if exc.code in (401, 403):
                    raise EnableBankingError(
                        f"Bank authorisation rejected (HTTP {exc.code}): {detail}",
                        code="auth_expired",
                    ) from exc
                if exc.code == 429:
                    retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                    raise EnableBankingError(
                        f"Rate limit reached (HTTP 429): {detail}",
                        code="rate_limited",
                        retry_after_seconds=retry_after,
                    ) from exc
                raise EnableBankingError(
                    f"Enable Banking returned HTTP {exc.code}: {detail}",
                    code="error",
                ) from exc
            except json.JSONDecodeError as exc:
                raise EnableBankingError(f"Enable Banking returned invalid JSON: {exc}", code="error") from exc
            except (urllib.error.URLError, TimeoutError, socket.gaierror, ConnectionError) as exc:
                last_exc = exc
                if attempt < len(WAKE_BACKOFF_SECONDS) and retry_offline and _is_dns_or_network_error(exc):
                    self.sleep_fn(WAKE_BACKOFF_SECONDS[attempt])
                    continue
                raise EnableBankingError(f"Network error contacting Enable Banking: {_sanitize_error(str(exc))}", code="offline") from exc

        raise EnableBankingError(f"Network error contacting Enable Banking: {_sanitize_error(str(last_exc))}", code="offline")


def _validate_redirect_url(redirect_uri: str) -> tuple[str, str]:
    parsed = urllib.parse.urlparse(redirect_uri.strip())
    hostname = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = -1
    valid_host = (
        (hostname.endswith(".ts.net") and hostname != "ts.net")
        or (hostname.endswith(".trycloudflare.com") and hostname != "trycloudflare.com")
    )
    if (
        parsed.scheme != "https"
        or not valid_host
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or parsed.path != "/callback"
        or parsed.query
        or parsed.fragment
    ):
        raise EnableBankingError(
            "Redirect URL must be HTTPS ending in /callback on a *.ts.net (Tailscale Funnel) "
            "or *.trycloudflare.com hostname, with no port, query, or fragment.",
            code="config_error",
        )
    return redirect_uri.strip(), hostname


def _make_callback_handler(
    expected_state: str,
    expected_host: str,
    result_box: dict[str, str],
    received_event: threading.Event,
) -> type[BaseHTTPRequestHandler]:
    class InstanceCallbackHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.request.settimeout(10)

        def _send_security_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")

        def do_GET(self) -> None:  # noqa: N802
            host_header = (self.headers.get("Host") or "").split(":", 1)[0].strip().lower()
            if expected_host and host_header not in {expected_host, "127.0.0.1", "localhost"}:
                self.send_response(403)
                self._send_security_headers()
                self.end_headers()
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self._send_security_headers()
                self.end_headers()
                return
            params = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items() if values}
            if not hmac.compare_digest(params.get("state", ""), expected_state):
                body = b"Invalid authorisation state."
                self.send_response(403)
                self._send_security_headers()
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            result_box.clear()
            result_box.update(params)
            received_event.set()
            content = b"NatWest authorisation received. You can close this tab and return to Coin."
            self.send_response(200)
            self._send_security_headers()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format: str, *args: object) -> None:
            return

    return InstanceCallbackHandler


def _start_managed_tunnel(mode: str, redirect_host: str | None) -> tuple[str | None, Callable[[], None]]:
    """Start Tailscale Funnel or Cloudflare Quick Tunnel and return (url_override, cleanup_fn)."""
    if mode == "none":
        return None, lambda: None

    chosen = mode
    if chosen == "auto":
        if redirect_host and redirect_host.endswith(".ts.net") and shutil.which("tailscale"):
            chosen = "tailscale"
        elif shutil.which("cloudflared") and (not redirect_host or redirect_host.endswith(".trycloudflare.com")):
            chosen = "cloudflare"
        else:
            return None, lambda: None

    if chosen == "tailscale":
        ts_bin = shutil.which("tailscale") or "/opt/homebrew/bin/tailscale"
        if not os.path.isfile(ts_bin):
            raise EnableBankingError("tailscale binary not found for --tunnel tailscale.", code="config_error")
        subprocess.run([ts_bin, "funnel", "--bg", str(LOCAL_CALLBACK[1])], check=True, timeout=20)

        def _cleanup_ts() -> None:
            try:
                subprocess.run([ts_bin, "funnel", "--https=443", "off"], capture_output=True, timeout=15, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass

        return None, _cleanup_ts

    if chosen == "cloudflare":
        cf_bin = shutil.which("cloudflared")
        if not cf_bin:
            raise EnableBankingError("cloudflared binary not found for --tunnel cloudflare.", code="config_error")
        proc = subprocess.Popen(
            [cf_bin, "tunnel", "--url", f"http://{LOCAL_CALLBACK[0]}:{LOCAL_CALLBACK[1]}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        discovered: list[str] = []
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline and proc.poll() is None:
                line = proc.stdout.readline() if proc.stdout else ""
                match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if match:
                    discovered.append(match.group(0) + "/callback")
                    break
        except Exception:
            proc.terminate()
            raise

        def _cleanup_cf() -> None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

        if not discovered:
            _cleanup_cf()
            raise EnableBankingError("Could not obtain a Cloudflare Quick Tunnel URL.", code="config_error")
        return discovered[0], _cleanup_cf

    raise EnableBankingError(f"Unsupported tunnel mode: {mode}", code="config_error")


def save_state(state_payload: dict, state_file: Path | None = None) -> None:
    """Atomically write state JSON with owner-only 0600 permissions."""
    sf = STATE_FILE if state_file is None else state_file
    bsc.atomic_write_json(sf, state_payload, prefix=".eb-state-")


def load_state(state_file: Path | None = None) -> dict:
    sf = STATE_FILE if state_file is None else state_file
    safe_path = _validate_private_file(sf, "Saved Enable Banking session file")
    try:
        data = json.loads(safe_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise EnableBankingError(f"Saved session file is invalid JSON: {safe_path}", code="config_error") from exc
    if not isinstance(data, dict) or not data.get("accounts"):
        raise EnableBankingError(f"Saved session file is incomplete: {safe_path}", code="config_error")
    return data


def is_configured(state_file: Path | None = None) -> bool:
    sf = STATE_FILE if state_file is None else state_file
    return sf.is_file() and not sf.is_symlink()


def authorize(client: Client, redirect_uri: str, *, tunnel_mode: str = "auto", state_file: Path | None = None) -> None:
    sf = STATE_FILE if state_file is None else state_file
    cleaned_redirect, redirect_host = _validate_redirect_url(redirect_uri)
    tunnel_url, cleanup_tunnel = _start_managed_tunnel(tunnel_mode, redirect_host)
    try:
        effective_redirect = tunnel_url or cleaned_redirect
        effective_redirect, effective_host = _validate_redirect_url(effective_redirect)
        if tunnel_url:
            print(f"Started temporary tunnel callback URL: {effective_redirect}")
            print("Make sure this exact URL is registered in your Enable Banking Control Panel.")

        state = b64url(os.urandom(24))
        valid_until = _iso_utc(_utc_now() + timedelta(days=90))
        auth = client.request("POST", "/auth", {
            "access": {"valid_until": valid_until, "transactions": True, "balances": True},
            "aspsp": {"country": "GB", "name": "NatWest"},
            "state": state,
            "redirect_url": effective_redirect,
            "psu_type": "personal",
            "language": "en",
        })
        url = auth.get("url")
        parsed_auth_url = urllib.parse.urlsplit(url or "")
        if (
            parsed_auth_url.scheme != "https"
            or parsed_auth_url.hostname != "auth.enablebanking.com"
            or parsed_auth_url.username
            or parsed_auth_url.password
        ):
            raise EnableBankingError("Authorization response did not include a valid Enable Banking URL", code="error")

        result_box: dict[str, str] = {}
        received = threading.Event()
        handler_cls = _make_callback_handler(state, effective_host, result_box, received)
        server = HTTPServer(LOCAL_CALLBACK, handler_cls)
        server.timeout = 1
        print("Opening NatWest authorisation in your browser. Sign in at NatWest and approve read access.")
        print(f"If it does not open, visit: {url}")
        webbrowser.open(url)
        try:
            deadline = time.monotonic() + 300
            while not received.is_set() and time.monotonic() < deadline:
                server.handle_request()
        finally:
            server.server_close()

        if not result_box:
            raise EnableBankingError(
                f"No authorisation callback received. Ensure {effective_redirect} is registered in Control Panel.",
                code="error",
            )
        if not hmac.compare_digest(result_box.get("state", ""), state):
            raise EnableBankingError("Authorisation callback state did not match; refusing response.", code="error")
        if result_box.get("error"):
            raise EnableBankingError(
                f"Bank consent failed: {_sanitize_error(result_box.get('error_description', result_box['error']))}",
                code="auth_expired",
            )
        code = result_box.get("code")
        if not code:
            raise EnableBankingError("Authorisation callback did not contain a code.", code="error")
        session = client.request("POST", "/sessions", {"code": code})
        account_rows = session.get("accounts") or []
        if not session.get("session_id") or not account_rows:
            raise EnableBankingError("Authorised session returned no accounts.", code="error")
        access_info = session.get("access") or {}
        state_payload = {
            "session_id": session["session_id"],
            "valid_until": access_info.get("valid_until") or valid_until,
            "accounts": account_rows,
        }
        save_state(state_payload, sf)
        print(f"Authorised {len(account_rows)} account(s). Session details saved locally to {sf}.")
        print("Next run: python src/enable_banking.py sync --dry-run")
    finally:
        cleanup_tunnel()


def pounds_to_pence(value: object) -> int:
    return bsc.provider_pounds_to_pence(value, error_cls=EnableBankingError)


def extract_account_number(account: dict) -> str:
    """Extract canonical 8-digit UK account number from Enable Banking account metadata."""
    candidates: list[object] = [account.get("account_id"), *(account.get("all_account_ids") or [])]
    while candidates:
        item = candidates.pop(0)
        if isinstance(item, dict):
            for key in ("iban", "bban", "identification", "other"):
                val = item.get(key)
                if isinstance(val, str):
                    canonical = canonical_uk_account_number(val)
                    if canonical:
                        return canonical
                elif isinstance(val, dict):
                    candidates.append(val)
            for val in item.values():
                if isinstance(val, (dict, list)):
                    candidates.append(val)
        elif isinstance(item, list):
            candidates.extend(item)
        elif isinstance(item, str):
            canonical = canonical_uk_account_number(item)
            if canonical:
                return canonical
    stable = account.get("identification_hash") or account.get("uid") or "unknown"
    return f"eb:{stable}"


def description_for(row: dict) -> str:
    remittance = row.get("remittance_information") or []
    if isinstance(remittance, str):
        remittance = [remittance]
    parts = [str(part).strip() for part in remittance if part is not None and str(part).strip()]
    if not parts:
        # ISO 20022: on DBIT (outflow), merchant/payee is creditor; on CRDT (inflow), sender is debtor.
        party = row.get("creditor") if row.get("credit_debit_indicator") == "DBIT" else row.get("debtor")
        if isinstance(party, dict) and party.get("name"):
            parts = [str(party["name"]).strip()]
    if not parts and row.get("note"):
        parts = [str(row["note"]).strip()]
    return " — ".join(parts)[:500] or "Open Banking transaction"


def fetch_transactions(client: Client, account_uid: str, start: date, end: date | None = None) -> list[dict]:
    date_to = end or date.today()
    params = urllib.parse.urlencode({"date_from": start.isoformat(), "date_to": date_to.isoformat()})
    encoded_uid = urllib.parse.quote(account_uid, safe="")
    path = f"/accounts/{encoded_uid}/transactions?{params}"
    transactions: list[dict] = []
    seen_keys: set[str] = set()

    for _page_num in range(MAX_PAGES):
        page = client.request("GET", path)
        rows = page.get("transactions")
        if isinstance(rows, list):
            transactions.extend(row for row in rows if isinstance(row, dict))
        continuation = page.get("continuation_key")
        if not continuation:
            break
        cont_str = str(continuation)
        if cont_str in seen_keys:
            raise EnableBankingError("Pagination continuation_key repeated; aborting to avoid infinite loop.", code="error")
        seen_keys.add(cont_str)
        path = f"/accounts/{encoded_uid}/transactions?{params}&{urllib.parse.urlencode({'continuation_key': cont_str})}"
    else:
        raise EnableBankingError(f"Exceeded max pagination limit ({MAX_PAGES} pages).", code="error")
    return transactions


def _resolve_linked_account(
    connection: sqlite3.Connection,
    account: dict,
    account_uid: str,
    account_key: str,
    extracted_number: str,
    account_label: str,
) -> tuple[int, str, str]:
    """Link an Enable Banking account to an existing local accounts row when canonical 8-digit numbers match."""
    existing_map = connection.execute(
        """SELECT e.account_id, a.account_number, a.account_name
           FROM enable_banking_accounts e JOIN accounts a USING(account_id)
           WHERE e.account_uid = ?""",
        (account_uid,),
    ).fetchone()
    if existing_map:
        return int(existing_map["account_id"]), str(existing_map["account_number"]), str(existing_map["account_name"])

    canonical = canonical_uk_account_number(extracted_number)
    matched_row = None
    if canonical:
        for row in connection.execute("SELECT account_id, account_number, account_name FROM accounts").fetchall():
            if canonical_uk_account_number(row["account_number"]) == canonical:
                matched_row = row
                break
    if matched_row is None:
        matched_row = connection.execute(
            "SELECT account_id, account_number, account_name FROM accounts WHERE account_number = ?",
            (extracted_number,),
        ).fetchone()

    if matched_row is None:
        connection.execute(
            "INSERT OR IGNORE INTO accounts (account_number, account_name) VALUES (?, ?)",
            (extracted_number, account_label),
        )
        matched_row = connection.execute(
            "SELECT account_id, account_number, account_name FROM accounts WHERE account_number = ?",
            (extracted_number,),
        ).fetchone()

    acct_id = int(matched_row["account_id"])
    acct_number = str(matched_row["account_number"])
    acct_name = str(matched_row["account_name"])
    connection.execute(
        """INSERT OR IGNORE INTO enable_banking_accounts
               (account_uid, account_id, identification_hash, canonical_number, display_name)
           VALUES (?, ?, ?, ?, ?)""",
        (account_uid, acct_id, account_key, canonical, account_label),
    )
    connection.commit()
    return acct_id, acct_number, acct_name


def _evaluate_consent_alerts(
    connection: sqlite3.Connection,
    valid_until_str: str | None,
    now: datetime,
    notify_fn: Callable[[str, str], None],
) -> bool:
    """Return True if consent is already expired."""
    expiry = _parse_iso_dt(valid_until_str)
    if expiry is None:
        return False
    remaining_seconds = (expiry - now).total_seconds()
    if remaining_seconds <= 0:
        _upsert_alert(
            connection,
            alert_key="consent_expired",
            severity="error",
            title="Coin: NatWest consent expired",
            message="Your 90-day NatWest Open Banking consent has expired. Renew it to resume automatic sync.",
            now=now,
            notify_cooldown_hours=24,
            notify_fn=notify_fn,
        )
        return True

    _resolve_alerts(connection, ["consent_expired"], now)
    days_left = int(remaining_seconds // 86_400)
    for milestone in reversed(CONSENT_MILESTONES_DAYS):
        if days_left <= milestone:
            _upsert_alert(
                connection,
                alert_key=f"consent_expiring_{milestone}d",
                severity="warn" if milestone > 3 else "error",
                title=f"Coin: NatWest consent expires in {days_left}d",
                message=f"Renew your Open Banking consent before {expiry.date().isoformat()} to keep automatic sync running.",
                now=now,
                notify_cooldown_hours=None,
                notify_fn=notify_fn,
            )
            break
    else:
        _resolve_alerts(connection, [f"consent_expiring_{m}d" for m in CONSENT_MILESTONES_DAYS], now)
    return False


def _parse_booked_rows(
    raw_rows: list[dict],
    *,
    account_key: str,
    account_number: str,
    account_name: str,
) -> tuple[list[tuple[Transaction, str, str]], int]:
    parsed: list[tuple[Transaction, str, str]] = []
    non_gbp = 0
    for row in raw_rows:
        if not isinstance(row, dict) or row.get("status") != "BOOK":
            continue
        tx_amount = row.get("transaction_amount") or {}
        if not isinstance(tx_amount, dict):
            continue
        currency = str(tx_amount.get("currency") or "").upper()
        if currency and currency != "GBP":
            non_gbp += 1
            continue
        raw_amount = tx_amount.get("amount")
        if raw_amount is None:
            continue
        amount = pounds_to_pence(raw_amount)
        indicator = str(row.get("credit_debit_indicator") or "").upper()
        amount = -abs(amount) if indicator == "DBIT" else abs(amount)

        transaction_date = row.get("booking_date") or row.get("transaction_date") or row.get("value_date")
        if not transaction_date or _parse_iso_date(str(transaction_date)) is None:
            continue
        transaction_date = str(transaction_date)[:10]

        bank_code = row.get("bank_transaction_code") or {}
        tx_type = (
            (bank_code.get("description") if isinstance(bank_code, dict) else None)
            or indicator
            or "Unspecified"
        )
        balance_obj = row.get("balance_after_transaction") or {}
        balance_amt = balance_obj.get("amount") if isinstance(balance_obj, dict) else None
        balance_pence = pounds_to_pence(balance_amt) if balance_amt is not None else None

        ref = str(row.get("entry_reference") or row.get("transaction_id") or "").strip()
        transaction = Transaction(
            source_row_number=len(parsed) + 1,
            transaction_date=transaction_date,
            transaction_type=str(tx_type),
            description=description_for(row),
            amount_pence=amount,
            balance_pence=balance_pence,
            account_name=account_name,
            account_number=account_number,
        )
        parsed.append((transaction, account_key, ref))
    return parsed, non_gbp


def _record_account_error(
    database: Path,
    *,
    account_uid: str,
    meta: sqlite3.Row | None,
    exc: EnableBankingError,
    now_dt: datetime,
    notify_fn: Callable[[str, str], None],
) -> None:
    now_iso = _iso_utc(now_dt)
    with _open_db(database) as connection:
        prev_failures = int(meta["consecutive_failures"]) if meta else 0
        next_failures = prev_failures + 1
        retry_until = (
            _iso_utc(now_dt + timedelta(seconds=exc.retry_after_seconds or 3600))
            if exc.code == "rate_limited"
            else None
        )
        connection.execute(
            """UPDATE enable_banking_accounts
               SET last_error_code=?, consecutive_failures=?, retry_after_utc=?, updated_at=?
               WHERE account_uid=?""",
            (exc.code, next_failures, retry_until, now_iso, account_uid),
        )
        if exc.code == "auth_expired":
            _upsert_alert(
                connection,
                alert_key="consent_expired",
                severity="error",
                title="Coin: NatWest consent invalid",
                message="NatWest rejected Open Banking access (HTTP 401/403). Renew consent to resume syncing.",
                now=now_dt,
                notify_cooldown_hours=24,
                notify_fn=notify_fn,
            )
        elif exc.code == "offline":
            last_ok = _parse_iso_dt(meta["last_success_at"]) if meta else None
            stale_hours = ((now_dt - last_ok).total_seconds() / 3600) if last_ok else 0.0
            if next_failures >= 3 or stale_hours >= 36:
                _upsert_alert(
                    connection,
                    alert_key="sync_offline",
                    severity="warn",
                    title="Coin: Bank sync unreachable",
                    message=f"Enable Banking has failed {next_failures} times in a row (offline/DNS).",
                    now=now_dt,
                    notify_cooldown_hours=24,
                    notify_fn=notify_fn,
                )
        elif exc.code == "rate_limited":
            bsc.record_rate_limit_alert(connection, provider_label="NatWest", now_dt=now_dt, notify_fn=notify_fn)
        else:
            _upsert_alert(
                connection,
                alert_key=f"account_error:{account_uid}",
                severity="error",
                title="Coin: Bank sync error",
                message=_sanitize_error(str(exc), 200),
                now=now_dt,
                notify_cooldown_hours=24,
                notify_fn=notify_fn,
            )
        connection.commit()


def _sync_unlocked(
    client: Client,
    database: Path,
    *,
    state_file: Path | None = None,
    since: date | None = None,
    dry_run: bool = False,
    force: bool = False,
    trigger: str = "manual",
    now: datetime | None = None,
    notify_fn: Callable[[str, str], None] = _send_macos_notification,
) -> SyncReport:
    sf = STATE_FILE if state_file is None else state_file
    now_dt = now or _utc_now()
    started_at = _iso_utc(now_dt)
    report = SyncReport(dry_run=dry_run)

    try:
        state = load_state(sf)
    except EnableBankingError as exc:
        report.status = "error"
        report.error_code = exc.code
        report.error_summary = _sanitize_error(str(exc))
        if not dry_run and database.exists():
            _record_sync_run(database, started_at=started_at, trigger=trigger, report=report, now_fn=_utc_now)
        raise

    if not database.is_file():
        raise EnableBankingError("Database is not initialized. Run ./.venv/bin/python src/setup.py first.", code="config_error")
    with _open_db(database) as connection:
        bsc.require_initialized_db(connection, error_cls=EnableBankingError)
        _ensure_sync_tables(connection)
        if not dry_run and _evaluate_consent_alerts(connection, state.get("valid_until"), now_dt, notify_fn):
            report.status = "auth_expired"
            report.error_code = "auth_expired"
            report.error_summary = "Bank consent has expired. Run authorize again to renew it."
            _record_sync_run(database, started_at=started_at, trigger=trigger, report=report, now_fn=_utc_now)
            raise EnableBankingError(report.error_summary, code="auth_expired")

    if dry_run:
        expiry = _parse_iso_dt(state.get("valid_until"))
        if expiry and expiry <= now_dt:
            raise EnableBankingError("Bank consent has expired. Run authorize again to renew it.", code="auth_expired")

    today = now_dt.date()
    earliest_allowed = today - timedelta(days=MAX_LOOKBACK_DAYS)
    errors: list[tuple[str, str]] = []

    for account in state["accounts"]:
        account_uid = str(account.get("uid") or "").strip()
        if not account_uid:
            continue
        account_key = str(account.get("identification_hash") or account_uid)
        account_label = str(account.get("name") or account.get("product") or "NatWest account")
        extracted_num = extract_account_number(account)
        report.accounts_attempted += 1

        with _open_db(database) as connection:
            _ensure_sync_tables(connection)
            acct_id, acct_number, acct_name = _resolve_linked_account(
                connection, account, account_uid, account_key, extracted_num, account_label,
            )
            meta = connection.execute(
                """SELECT last_booked_date, last_success_at, consecutive_failures, retry_after_utc
                   FROM enable_banking_accounts WHERE account_uid = ?""",
                (account_uid,),
            ).fetchone()

        if not force and not dry_run and meta is not None:
            retry_after_dt = _parse_iso_dt(meta["retry_after_utc"])
            if retry_after_dt and now_dt < retry_after_dt:
                errors.append(("rate_limited", f"Account cooling down until {_iso_utc(retry_after_dt)}"))
                continue
            last_ok = _parse_iso_dt(meta["last_success_at"])
            if last_ok and (now_dt - last_ok).total_seconds() < COOLDOWN_HOURS * 3600 and trigger == "scheduled":
                report.accounts_succeeded += 1
                continue

        if since is not None:
            start_date = max(since, earliest_allowed)
        elif meta is not None and meta["last_booked_date"]:
            last_booked = _parse_iso_date(meta["last_booked_date"])
            start_date = max(last_booked - timedelta(days=INCREMENTAL_OVERLAP_DAYS), earliest_allowed) if last_booked else earliest_allowed
        else:
            start_date = earliest_allowed

        try:
            raw_rows = fetch_transactions(client, account_uid, start_date, end=today)
            parsed_items, non_gbp = _parse_booked_rows(
                raw_rows, account_key=account_key, account_number=acct_number, account_name=acct_name,
            )
            report.non_gbp_skipped += non_gbp
        except EnableBankingError as exc:
            errors.append((exc.code, str(exc)))
            if not dry_run:
                _record_account_error(database, account_uid=account_uid, meta=meta, exc=exc, now_dt=now_dt, notify_fn=notify_fn)
            continue

        ok, err_msg = bsc.import_account_transactions(
            database,
            report=report,
            parsed_items=parsed_items,
            account_uid=account_uid,
            account_key=account_key,
            acct_id=acct_id,
            acct_number=acct_number,
            pseudo_filename=f"enable-banking-{acct_number}-{today.isoformat()}.json",
            now_dt=now_dt,
            dry_run=dry_run,
            resolve_alert_keys=["sync_offline", "rate_limited", "consent_expired", f"account_error:{account_uid}"],
        )
        if not ok and err_msg:
            errors.append(("error", err_msg))

    if errors:
        report.error_code = errors[0][0]
        report.error_summary = _sanitize_error("; ".join(msg for _c, msg in errors))
        if report.accounts_succeeded > 0:
            report.status = "partial"
        elif errors[0][0] in {"auth_expired", "rate_limited", "offline"}:
            report.status = errors[0][0]
        else:
            report.status = "error"
    else:
        report.status = "ok"

    _record_sync_run(database, started_at=started_at, trigger=trigger, report=report, now_fn=_utc_now)
    return report


def sync(
    client: Client,
    database: Path = DATABASE,
    *,
    state_file: Path | None = None,
    lock_file: Path | None = None,
    since: date | None = None,
    dry_run: bool = False,
    force: bool = False,
    trigger: str = "manual",
    now: datetime | None = None,
    notify_fn: Callable[[str, str], None] = _send_macos_notification,
) -> SyncReport:
    """Acquire an exclusive lockfile and run a hardened incremental bank sync."""
    sf = STATE_FILE if state_file is None else state_file
    effective_lock = lock_file or (database.parent / "enable_banking.lock")
    return bsc.run_with_sync_lock(
        effective_lock,
        lambda: _sync_unlocked(
            client,
            database,
            state_file=sf,
            since=since,
            dry_run=dry_run,
            force=force,
            trigger=trigger,
            now=now,
            notify_fn=notify_fn,
        ),
        error_cls=EnableBankingError,
    )


def get_sync_status(database: Path = DATABASE, state_file: Path | None = None) -> dict[str, object]:
    """Return structured sync health, consent expiry countdown, recent runs, and active alerts."""
    sf = STATE_FILE if state_file is None else state_file
    configured = is_configured(sf)
    status = bsc.get_sync_status(database)
    status["configured"] = configured
    if configured:
        try:
            state = load_state(sf)
            valid_until = state.get("valid_until")
            status["valid_until"] = valid_until
            expiry = _parse_iso_dt(valid_until)
            if expiry:
                status["days_until_expiry"] = int((expiry - _utc_now()).total_seconds() // 86_400)
        except EnableBankingError:
            pass
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("authorize", "sync", "status", "accounts"),
        help="authorize NatWest, sync transactions, or inspect sync status/accounts",
    )
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--since", type=str, default=None, help="Override start date (YYYY-MM-DD, capped at 89d)")
    parser.add_argument("--dry-run", action="store_true", help="Preview matches and new rows without writing")
    parser.add_argument("--force", action="store_true", help="Bypass 6-hour per-account cooldown")
    parser.add_argument("--trigger", choices=("manual", "scheduled"), default="manual")
    parser.add_argument("--tunnel", choices=("auto", "tailscale", "cloudflare", "none"), default="auto")
    args = parser.parse_args()

    try:
        db_path = args.database.expanduser().resolve()
        if args.action == "status":
            print(json.dumps(get_sync_status(db_path), indent=2))
            return 0
        if args.action == "accounts":
            state = load_state()
            for acct in state.get("accounts", []):
                uid = acct.get("uid", "")
                name = acct.get("name") or acct.get("product") or "NatWest account"
                num = extract_account_number(acct)
                print(f"{name}\t{num}\tuid={uid}")
            return 0

        app_id, key_path, key_pem_text = application_config()
        client = Client(app_id, key_path, key_pem_text)

        if args.action == "authorize":
            redirect_uri = os.environ.get("COIN_ENABLE_BANKING_REDIRECT_URL", "").strip()
            if not redirect_uri and args.tunnel in ("cloudflare", "auto") and not shutil.which("tailscale"):
                redirect_uri = "https://placeholder.trycloudflare.com/callback"
            if not redirect_uri:
                raise EnableBankingError(
                    "Set COIN_ENABLE_BANKING_REDIRECT_URL (e.g. https://your-machine.tailnet.ts.net/callback).",
                    code="config_error",
                )
            authorize(client, redirect_uri, tunnel_mode=args.tunnel)
            return 0

        since_date = None
        if args.since:
            since_date = _parse_iso_date(args.since)
            if since_date is None:
                raise EnableBankingError(f"Invalid --since date (expected YYYY-MM-DD): {args.since}", code="config_error")

        report = sync(
            client,
            db_path,
            since=since_date,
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
                "would_import": report.would_import,
                "matched_existing": report.matched_existing,
            }, indent=2))
            return 0

        print(
            f"Sync {report.status}: {report.transactions_imported} imported, "
            f"{report.duplicates_skipped} skipped, "
            f"{report.accounts_succeeded}/{report.accounts_attempted} accounts succeeded."
        )
        if report.error_summary:
            print(f"Warning/Error: {report.error_summary}", file=sys.stderr)
            return 1 if report.status != "partial" else 0
        return 0
    except (bsc.BankSyncError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
