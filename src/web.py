#!/usr/bin/env python3
"""Run Coin's local dashboard and watched-folder service."""

from __future__ import annotations

import hashlib
import gzip
import html
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import bank_sync_core
from classifier_service import MODEL_NAME, TrainingDataUnavailableError, predict_many, train_from_database
import enable_banking
from import_natwest import (
    AUTO_APPROVE_CONFIDENCE,
    apply_high_confidence_model_matches,
    apply_merchant_training_matches,
    money,
)
from review_clustering import (
    review_group_compatible,
    review_group_key,
    review_group_title,
    review_grouping_key,
    review_location,
    review_merchant_groups_compatible,
    review_merchant_similarity,
)
import synci_sync
from review_model_errors import classify_holdout, record_label, undo_label
from review_transactions import add_or_update_training_example, apply_exact_training_matches, save_choice
import spending_alerts
from watcher import ACTIVITY, ARCHIVED, INBOX, REJECTED, scan_once, start_watcher


ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / "data" / "coin.sqlite"
PORT = int(os.environ.get("COIN_PORT", "8765"))
PAGE_SIZE = 60
CATEGORY_COLORS = {
    "groceries": "#9bd49a",
    "utilities": "#84b6a5",
    "rent": "#d0ae75",
    "transport": "#84aecd",
    "education": "#c19ad9",
    "going out": "#df9a78",
    "retail": "#c7a078",
    "activities": "#9eadd8",
    "medical": "#d89191",
    "holiday": "#8fc9c3",
    "miscellaneous": "#9eaca1",
    "income": "#9bd49a",
    "transfer": "#788b80",
}


def esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def money_number(pence: int | None) -> str:
    return f"{(pence or 0) / 100:,.2f}"


def category_color(name: str) -> str:
    return CATEGORY_COLORS.get(name.casefold(), "#9eaca1")


def category_tag(name: str) -> str:
    return f'<span class="category-tag" style="--category-color:{category_color(name)}">{esc(name)}</span>'


def category_options_html(
    category_rows: list[sqlite3.Row], selected_id: int | None = None,
    placeholder: str = "Choose category", *, empty_option: str | None = None,
) -> str:
    """Render shared category options with the correct color metadata."""
    has_selection = any(row["category_id"] == selected_id for row in category_rows)
    options = []
    if empty_option is not None:
        options.append(
            f'<option value="" {"selected" if not has_selection else ""}>{esc(empty_option)}</option>'
        )
    elif not has_selection:
        options.append(f'<option value="" disabled selected>{esc(placeholder)}</option>')
    options.extend(
        f'<option data-color="{category_color(row["name"])}" value="{row["category_id"]}" '
        f'{"selected" if has_selection and row["category_id"] == selected_id else ""}>'
        f'{esc(row["name"])}</option>'
        for row in category_rows
    )
    return "".join(options)


def category_select_html(
    category_rows: list[sqlite3.Row], selected_id: int | None = None, *,
    aria_label: str = "Category", attributes: str = "", required: bool = False,
) -> str:
    """Render a category picker with the app-wide shared styling hook."""
    required_attribute = " required" if required else ""
    return (
        f'<select class="category-select" name="category_id" aria-label="{esc(aria_label)}" '
        f'{attributes}{required_attribute}>'
        f'{category_options_html(category_rows, selected_id)}</select>'
    )


def category_edit_form(
    transaction_id: int, selector: str, return_to: str, *, button_class: str = "button"
) -> str:
    """Render the standard inline transaction category editor used across tables."""
    return (
        f'<form class="inline-edit" data-category-form data-transaction-id="{transaction_id}" '
        f'method="post" action="/categorize"><input type="hidden" name="transaction_id" '
        f'value="{transaction_id}"><input type="hidden" name="return_to" value="{esc(return_to)}">'
        f'{selector}<button class="{esc(button_class)}" type="submit">Save</button>'
        '<small class="save-state" aria-live="polite"></small></form>'
    )


_review_page_cache_lock = threading.Lock()
_review_page_cache_signature: tuple[object, ...] | None = None
_review_page_cache_html = ""
_bank_sync_lock = threading.Lock()
_bank_sync_running = False
_bank_sync_last_error: str | None = None
_bank_scheduler_thread: threading.Thread | None = None
_bank_status_cache_lock = threading.Lock()
_bank_status_cache_ts: float = 0.0
_bank_status_cache_db: Path | None = None
_bank_status_cache_value: dict[str, object] | None = None
_BANK_STATUS_CACHE_TTL = 2.0


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DATABASE, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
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


def _review_cache_signature(connection: sqlite3.Connection) -> tuple[object, ...]:
    db_stat = DATABASE.stat()
    wal_path = DATABASE.with_name(DATABASE.name + "-wal")
    wal_sig = (0, 0)
    if wal_path.exists():
        try:
            wst = wal_path.stat()
            wal_sig = (wst.st_mtime_ns, wst.st_size)
        except OSError:
            pass
    tx_state = connection.execute(
        """SELECT COUNT(*), COALESCE(MAX(transaction_id), 0),
                  SUM(CASE WHEN review_required=1 OR category_id IS NULL THEN 1 ELSE 0 END),
                  COALESCE(SUM(COALESCE(category_id, 0)), 0)
           FROM transactions"""
    ).fetchone()
    return (
        db_stat.st_mtime_ns,
        db_stat.st_size,
        wal_sig[0],
        wal_sig[1],
        int(tx_state[0]),
        int(tx_state[1]),
        int(tx_state[2] or 0),
        int(tx_state[3]),
        date.today().isoformat(),
    )


def _format_relative_age(iso_ts: str | None) -> str:
    if not iso_ts:
        return "never"
    parsed = bank_sync_core.parse_iso_dt(iso_ts)
    if parsed is None:
        return str(iso_ts)[:16]
    seconds = max(0, int((bank_sync_core.utc_now() - parsed).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86_400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86_400}d ago"


def _active_bank_provider() -> str | None:
    if synci_sync.is_configured():
        return "synci"
    if enable_banking.is_configured():
        return "enable_banking"
    return None


def _invalidate_bank_status_cache() -> None:
    global _bank_status_cache_ts, _bank_status_cache_db, _bank_status_cache_value
    with _bank_status_cache_lock:
        _bank_status_cache_ts = 0.0
        _bank_status_cache_db = None
        _bank_status_cache_value = None


def _bank_sync_snapshot(*, bypass_cache: bool = False) -> dict[str, object]:
    global _bank_status_cache_ts, _bank_status_cache_db, _bank_status_cache_value
    now_mono = time.monotonic()
    if not bypass_cache:
        with _bank_status_cache_lock:
            if (
                _bank_status_cache_value is not None
                and _bank_status_cache_db == DATABASE
                and (now_mono - _bank_status_cache_ts) < _BANK_STATUS_CACHE_TTL
            ):
                cached = dict(_bank_status_cache_value)
                with _bank_sync_lock:
                    cached["running"] = _bank_sync_running
                    cached["last_thread_error"] = _bank_sync_last_error
                return cached
    provider = _active_bank_provider()
    if provider == "synci":
        status = synci_sync.get_sync_status(DATABASE)
        status["provider"] = synci_sync.PROVIDER_NAME
    else:
        status = enable_banking.get_sync_status(DATABASE)
        status["provider"] = "Enable Banking" if provider == "enable_banking" else "Synci (SimpleFIN)"
    with _bank_status_cache_lock:
        _bank_status_cache_ts = now_mono
        _bank_status_cache_db = DATABASE
        _bank_status_cache_value = dict(status)
    with _bank_sync_lock:
        status["running"] = _bank_sync_running
        status["last_thread_error"] = _bank_sync_last_error
    return status


def _start_bank_sync(trigger: str = "manual", *, force: bool = False, backfill: bool = False) -> bool:
    global _bank_sync_running, _bank_sync_last_error
    with _bank_sync_lock:
        if _bank_sync_running:
            return False
        _bank_sync_running = True
        _bank_sync_last_error = None
    _invalidate_bank_status_cache()

    def _worker() -> None:
        global _bank_sync_running, _bank_sync_last_error
        try:
            provider = _active_bank_provider()
            if provider == "synci":
                client = synci_sync.SynciClient(synci_sync.load_access_url())
                report = synci_sync.sync(client, DATABASE, backfill=backfill, force=(force or backfill), trigger=trigger)
            else:
                app_id, key_path, key_pem_text = enable_banking.application_config()
                client = enable_banking.Client(app_id, key_path, key_pem_text)
                report = enable_banking.sync(client, DATABASE, force=(force or backfill), trigger=trigger)
            if report.error_summary:
                with _bank_sync_lock:
                    _bank_sync_last_error = bank_sync_core.redact_secrets(report.error_summary, 300)
        except Exception as exc:
            with _bank_sync_lock:
                _bank_sync_last_error = bank_sync_core.redact_secrets(str(exc), 300)
        finally:
            with _bank_sync_lock:
                _bank_sync_running = False
            _invalidate_bank_status_cache()

    threading.Thread(target=_worker, name="bank-sync-worker", daemon=True).start()
    return True


def _bank_scheduler_loop() -> None:
    while True:
        try:
            if DATABASE.is_file() and _active_bank_provider() is not None:
                status = _bank_sync_snapshot()
                last_run = status.get("last_run")
                should_sync = True
                if isinstance(last_run, dict) and last_run.get("started_at"):
                    last_dt = bank_sync_core.parse_iso_dt(str(last_run["started_at"]))
                    if last_dt and (bank_sync_core.utc_now() - last_dt).total_seconds() < 12 * 3600:
                        should_sync = False
                if should_sync:
                    _start_bank_sync(trigger="scheduled")
        except Exception:
            pass
        threading.Event().wait(900)


def start_bank_sync_scheduler() -> threading.Thread | None:
    global _bank_scheduler_thread
    if _active_bank_provider() is None:
        return None
    if _bank_scheduler_thread is None or not _bank_scheduler_thread.is_alive():
        _bank_scheduler_thread = threading.Thread(
            target=_bank_scheduler_loop, name="bank-sync-scheduler", daemon=True
        )
        _bank_scheduler_thread.start()
    return _bank_scheduler_thread


def categories(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute("SELECT category_id,name,kind FROM categories WHERE name<>'Uncategorised' ORDER BY kind,name").fetchall()


def _asset_url(route: str, path: Path) -> str:
    try:
        return f"{route}?v={int(path.stat().st_mtime)}"
    except OSError:
        return route


def shell(title: str, active: str, body: str, notice: str = "", *, bank_status: dict[str, object] | None = None) -> str:
    nav = [("/", "Overview", "home"), ("/transactions", "Transactions", "transactions"),
           ("/review", "Review", "review"), ("/imports", "Imports", "imports"),
           ("/tools", "Tools", "tools")]
    links = "".join(f'<a class="navlink {"active" if key == active else ""}" href="{url}">{label}</a>' for url,label,key in nav)
    notice_html = f'<div class="notice" role="status" data-auto-dismiss>{esc(notice)}</div>' if notice else ""
    if bank_status is None:
        bank_status = _bank_sync_snapshot()
    alerts = bank_status.get("active_alerts") or []
    alert_parts = []
    for alert in alerts:
        sev = str(alert.get("severity") or "info")
        sev_class = "alert-error" if sev == "error" else ("alert-warn" if sev == "warn" else "alert-info")
        key = str(alert.get("alert_key") or "")
        alert_parts.append(
            f'<div class="alert-banner {sev_class}" role="alert" data-alert-key="{esc(key)}">'
            f'<div><strong>{esc(alert.get("title") or "Bank sync alert")}</strong> · {esc(alert.get("message") or "")}</div>'
            f'<div class="alert-actions"><a class="button" href="/imports">Details</a>'
            f'<form method="post" action="/bank-sync/alerts/dismiss" data-dismiss-alert-form>'
            f'<input type="hidden" name="alert_key" value="{esc(key)}">'
            f'<button class="button button-quiet" type="submit">Dismiss</button></form></div></div>'
        )
    alerts_html = "".join(alert_parts)

    indicator_html = ""
    if bank_status.get("configured") or bank_status.get("recent_runs") or alerts:
        days_left = bank_status.get("days_until_expiry")
        last_run = bank_status.get("last_run")
        has_error = any(a.get("severity") == "error" for a in alerts) or (
            isinstance(last_run, dict) and last_run.get("status") in {"auth_expired", "error", "offline"}
        )
        has_warn = (isinstance(days_left, int) and days_left <= 14) or any(a.get("severity") == "warn" for a in alerts)
        ind_cls = "bank-indicator bank-error" if has_error else ("bank-indicator bank-warn" if has_warn else "bank-indicator")
        if bank_status.get("running"):
            ind_label = "bank: syncing…"
        elif isinstance(days_left, int) and days_left <= 0:
            ind_label = "bank: expired"
        elif has_error:
            ind_label = "bank: error"
        elif isinstance(days_left, int) and days_left <= 14:
            ind_label = f"bank: {days_left}d left"
        elif isinstance(last_run, dict):
            ind_label = f"bank: {_format_relative_age(last_run.get('finished_at') or last_run.get('started_at'))}"
        else:
            ind_label = "bank: ready"
        indicator_html = f'<a class="{ind_cls}" href="/imports"><i></i>{esc(ind_label)}</a>'

    icon_url = _asset_url("/app-icon.png", ROOT / "public" / "app-icon.png")
    css_url = _asset_url("/style.css", ROOT / "src" / "style.css")
    js_url = _asset_url("/app.js", ROOT / "src" / "app.js")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · Coin</title><link rel="icon" type="image/png" href="{icon_url}"><link rel="stylesheet" href="{css_url}"><script src="{js_url}" defer></script></head><body>
      <header class="mast"><a class="brand" href="/">Coin<span class="brand-dot" aria-hidden="true"></span></a><nav data-main-nav>{links}<span class="nav-indicator" data-nav-indicator aria-hidden="true"></span></nav><div class="mast-status">{indicator_html}</div></header>
      <main class="main">{alerts_html}{notice_html}{body}</main>
      </body></html>"""


def query_period(period: str, anchor: date) -> tuple[str, str] | None:
    if period == "week":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=6)
    elif period == "year":
        start, end = date(anchor.year, 1, 1), date(anchor.year, 12, 31)
    elif period == "all":
        return None
    else:
        start = anchor.replace(day=1)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start.isoformat(), end.isoformat()


def clamp_period_anchor(period: str, anchor: date, today: date | None = None) -> date:
    """Keep date navigation within the period containing today, including its future days."""
    current_bounds = query_period(period, today or date.today())
    if current_bounds is None:
        return anchor
    latest_allowed = date.fromisoformat(current_bounds[1])
    return min(anchor, latest_allowed)


def _resolve_period(period: str, anchor_text: str, *, default_period: str = "month") -> tuple[str, date, tuple[str, str] | None, str]:
    """Normalize period/date inputs and return (period, clamped_anchor, bounds, range_label)."""
    if period not in {"week", "month", "year", "all"}:
        period = default_period
    try:
        anchor = date.fromisoformat(anchor_text) if anchor_text else date.today()
    except ValueError:
        anchor = date.today()
    anchor = clamp_period_anchor(period, anchor, date.today())
    bounds = query_period(period, anchor)
    if bounds is None:
        return period, anchor, None, "all dates"
    start_date, end_date = date.fromisoformat(bounds[0]), date.fromisoformat(bounds[1])
    if period == "week":
        range_label = f"{start_date:%d %b} – {end_date:%d %b %Y}"
    elif period == "month":
        range_label = start_date.strftime("%B %Y")
    else:
        range_label = str(start_date.year)
    return period, anchor, bounds, range_label


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def _spending_trend_series(connection: sqlite3.Connection, period: str, anchor: date) -> list[dict[str, object]]:
    """Return chronological spending buckets with per-category totals for a minimal sparkline."""
    buckets: list[tuple[str, str, str]] = []
    today = date.today()
    if period == "week":
        week_start = anchor - timedelta(days=anchor.weekday())
        for offset in range(-15, 1):
            ws = week_start + timedelta(days=offset * 7)
            we = ws + timedelta(days=6)
            buckets.append((ws.strftime("%d %b"), ws.isoformat(), we.isoformat()))
    elif period == "year":
        last_month = today.month if anchor.year == today.year else 12
        for m in range(1, last_month + 1):
            ms = date(anchor.year, m, 1)
            me = (ms.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            buckets.append((ms.strftime("%b"), ms.isoformat(), me.isoformat()))
    elif period == "all":
        for offset in range(-35, 1):
            y, m = _shift_month(today.year, today.month, offset)
            ms = date(y, m, 1)
            me = (ms.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            buckets.append((ms.strftime("%b %y"), ms.isoformat(), me.isoformat()))
    else:
        for offset in range(-17, 1):
            y, m = _shift_month(anchor.year, anchor.month, offset)
            ms = date(y, m, 1)
            me = (ms.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            buckets.append((ms.strftime("%b"), ms.isoformat(), me.isoformat()))

    if not buckets:
        return []
    range_start, range_end = buckets[0][1], buckets[-1][2]
    rows = connection.execute(
        """SELECT t.transaction_date, t.category_id, COALESCE(-t.amount_pence, 0) AS amt
           FROM transactions t JOIN categories c ON c.category_id=t.category_id
           WHERE c.kind='spending' AND t.amount_pence<0 AND t.review_required=0
             AND t.transaction_date BETWEEN ? AND ?""",
        (range_start, range_end),
    ).fetchall()

    totals = [0 for _ in buckets]
    by_cats: list[dict[str, int]] = [{} for _ in buckets]
    for r in rows:
        dt = r["transaction_date"]
        amt = int(r["amt"])
        cat_key = str(r["category_id"])
        for idx, (_lbl, bs, be) in enumerate(buckets):
            if bs <= dt <= be:
                totals[idx] += amt
                by_cats[idx][cat_key] = by_cats[idx].get(cat_key, 0) + amt
                break

    series = [
        {"label": buckets[idx][0], "total": totals[idx], "by_cat": by_cats[idx]}
        for idx in range(len(buckets))
    ]
    if period in ("week", "month", "all"):
        first_nonzero = next((i for i, item in enumerate(series) if int(item["total"]) > 0), None)
        if first_nonzero is not None and len(series) - first_nonzero >= 2:
            series = series[first_nonzero:]
    return series


def _sparkline_svg(series: list[dict[str, object]], period: str = "month") -> str:
    if len(series) < 2:
        return ""
    values = [int(item["total"]) for item in series]
    min_v, max_v = min(values), max(values)
    span = (max_v - min_v) or 1
    w, h, pad_x, pad_y = 360.0, 28.0, 4.0, 4.0
    step = (w - 2 * pad_x) / (len(values) - 1)
    coords = []
    for idx, val in enumerate(values):
        x = pad_x + idx * step
        y = pad_y + (1.0 - (val - min_v) / span) * (h - 2 * pad_y)
        coords.append((x, y))
    points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    last_x, last_y = coords[-1]
    trend_labels = {
        "week": "Weekly trend",
        "month": "Monthly trend",
        "year": "Yearly trend",
    }
    trend_label = trend_labels.get(period, "Spending trend")
    payload = esc(json.dumps(series, separators=(",", ":")))
    return (
        f'<svg class="spend-sparkline" viewBox="0 0 360 28" width="360" height="28" '
        f'role="img" aria-label="{esc(trend_label)}" data-trend-series="{payload}">'
        f'<title>{esc(trend_label)}</title>'
        f'<polyline class="sparkline-line" data-sparkline-line points="{points}"/>'
        f'<circle class="sparkline-dot" data-sparkline-dot cx="{last_x:.1f}" cy="{last_y:.1f}" r="2.5"/>'
        f'</svg>'
    )


def dashboard(period: str = "month", anchor_text: str = "") -> str:
    today = date.today()
    period, anchor, bounds, range_label = _resolve_period(period, anchor_text, default_period="month")
    with db() as connection:
        date_clause, date_params = ("", []) if bounds is None else (" AND t.transaction_date BETWEEN ? AND ?", list(bounds))
        stats = connection.execute(
            f"""SELECT COUNT(*) AS total,
                SUM(CASE WHEN t.review_required=1 OR t.category_id IS NULL THEN 1 ELSE 0 END) AS pending,
                COALESCE(SUM(CASE WHEN c.kind='spending' AND t.amount_pence<0 AND t.review_required=0 THEN -t.amount_pence ELSE 0 END),0) AS spend
               FROM transactions t LEFT JOIN categories c ON c.category_id=t.category_id
               WHERE 1=1 {date_clause}""", date_params
        ).fetchone()
        breakdown = connection.execute(
            f"""SELECT c.category_id,c.name,COALESCE(SUM(-t.amount_pence),0) AS total,COUNT(*) AS n
                FROM transactions t JOIN categories c ON c.category_id=t.category_id
                WHERE c.kind='spending' AND t.amount_pence<0 AND t.review_required=0 {date_clause}
                GROUP BY c.category_id ORDER BY total DESC""", date_params
        ).fetchall()
        recent = connection.execute(
            f"""SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,t.review_required,
                      t.category_source,c.name AS category,a.account_name
               FROM transactions t LEFT JOIN categories c ON c.category_id=t.category_id
               JOIN accounts a ON a.account_id=t.account_id WHERE 1=1 {date_clause}
               ORDER BY t.transaction_date DESC,t.transaction_id DESC LIMIT 8""", date_params
        ).fetchall()
        trend_series = _spending_trend_series(connection, period, anchor)
        alert_settings = spending_alerts.get_settings(connection) if period in ("week", "month") else None
        imports = connection.execute("SELECT COUNT(*) FROM imports").fetchone()[0]
    max_total = max([row["total"] for row in breakdown], default=1) or 1
    bars = "".join(
        f'''<details class="category-detail" data-category-details data-category-id="{row["category_id"]}"
             data-category-name="{esc(row["name"])}" data-category-total-pence="{row["total"]}"
             data-period="{period}" data-date="{anchor.isoformat()}" style="--category-color:{category_color(row["name"])}">
          <summary><span class="category-name"><button type="button" class="category-swatch" data-category-toggle aria-pressed="false" title="Exclude {esc(row["name"])} from total" aria-label="Exclude {esc(row["name"])} from total"></button><span class="category-label">{esc(row["name"])}</span></span>
            <span class="bartrack"><span class="barfill" data-bar-fill style="width:{max(3,round(100*row["total"]/max_total))}%"></span></span>
            <strong class="barvalue">{money(row["total"])}</strong>
            <small>{row["n"]} transaction{"s" if row["n"] != 1 else ""}</small>
          </summary><div class="category-transactions" data-category-transactions data-loaded="false"><small>Open to view transactions</small></div>
        </details>'''
        for row in breakdown
    ) or '<p class="empty">No confirmed spending in this period yet.</p>'
    periods = "".join(f'<a class="seg {"selected" if p==period else ""}" href="/?period={p}&amp;date={anchor.isoformat()}">{label}</a>' for p,label in [("week","Week"),("month","Month"),("year","Year"),("all","All")])
    if bounds:
        start_date, end_date = date.fromisoformat(bounds[0]), date.fromisoformat(bounds[1])
        previous_link = f'<a class="range-arrow" aria-label="Previous period" href="/?period={period}&amp;date={(start_date-timedelta(days=1)).isoformat()}">‹</a>'
        current_period_start = date.fromisoformat(query_period(period, today)[0])
        period_ceiling = query_period(period, today)[1]
        next_link = (
            f'<a class="range-arrow" aria-label="Next period" href="/?period={period}&amp;date={(end_date+timedelta(days=1)).isoformat()}">›</a>'
            if end_date < current_period_start else '<span class="range-arrow range-arrow-placeholder" aria-hidden="true"></span>'
        )
    else:
        previous_link = '<span class="range-arrow range-arrow-placeholder" aria-hidden="true"></span>'
        next_link = '<span class="range-arrow range-arrow-placeholder" aria-hidden="true"></span>'
    review_href = "/review" if period == "all" else f"/review?period={period}&amp;date={anchor.isoformat()}"
    transactions_href = "/transactions" if bounds is None else f"/transactions?from={bounds[0]}&amp;to={bounds[1]}"
    sparkline_html = _sparkline_svg(trend_series, period)
    week_pace_html = ""
    if period in ("week", "month") and alert_settings:
        target_pence = alert_settings.get("weekly_target_pence")
        if isinstance(target_pence, int) and target_pence > 0:
            excluded_cats = set(alert_settings.get("excluded_categories") or [])
            eligible_spend = sum(int(r["total"]) for r in breakdown if str(r["name"]) not in excluded_cats)
            if period == "week":
                period_target_pence = target_pence
                target_label = "weekly target"
            elif bounds:
                days_in_month = (end_date - start_date).days + 1
                period_target_pence = int(round((target_pence * days_in_month / 7.0) / 100.0)) * 100
                target_label = "monthly target"
            else:
                period_target_pence = 0
                target_label = ""
            if period_target_pence > 0:
                pace_pct = min(100, int(round(100.0 * eligible_spend / period_target_pence)))
                over_cls = " is-over" if eligible_spend > period_target_pence else ""
                week_pace_html = (
                    f'<div class="week-pace">'
                    f'<div class="week-pace-track"><span class="week-pace-fill{over_cls}" style="width:{pace_pct}%"></span></div>'
                    f'<small class="week-pace-meta">{esc(f"{money(eligible_spend)} / {money(period_target_pence)} {target_label}")}</small>'
                    f'</div>'
                )
    date_form = (
        '<form class="range-date-form range-date-placeholder" aria-hidden="true"><input type="date" tabindex="-1"><button type="button" tabindex="-1">Go</button></form>'
        if period == "all"
        else f'<form class="range-date-form" method="get" action="/"><input type="hidden" name="period" value="{period}"><input type="date" name="date" value="{anchor.isoformat()}" max="{period_ceiling}" aria-label="Choose a date"><button type="submit">Go</button></form>'
    )
    tr = "".join(f'<tr><td>{esc(r["transaction_date"])}</td><td class="merchant">{esc(r["raw_description"])}</td><td>{esc(r["account_name"])}</td><td>{category_tag(r["category"] or "Uncategorised")}</td><td class="amount {"negative" if r["amount_pence"]<0 else "positive"}">{money_number(r["amount_pence"])}</td></tr>' for r in recent)
    body = f"""<div class="page-head"><h1>Overview</h1><div class="range-tools"><div class="segmented">{periods}</div><div class="range-picker">{previous_link}<strong>{range_label}</strong>{next_link}{date_form}</div></div></div>
      <section class="stats overview-stats"><div class="total-spending"><small data-total-spending-label data-base-label="Total spending · {esc(range_label)}">Total spending · {esc(range_label)}</small><div class="total-spending-row"><strong data-total-spending-value data-base-total-pence="{stats["spend"]}">{money(stats["spend"])}</strong>{sparkline_html}</div>{week_pace_html}</div><div><small>To review</small><strong><a href="{review_href}" data-spa-link>{stats["pending"] or 0}</a></strong></div></section>
      <section class="panel"><div class="panel-head"><h2>Categories</h2><a href="{transactions_href}" data-spa-link>All transactions →</a></div>{bars}</section>
      <section class="panel"><div class="panel-head"><h2>Recent</h2><a href="{transactions_href}" data-spa-link>Browse →</a></div><div class="table-wrap"><table><thead><tr><th>Date</th><th>Description</th><th>Account</th><th>Category</th><th class="right">Amount (£)</th></tr></thead><tbody>{tr or '<tr><td colspan="5" class="empty">No transactions</td></tr>'}</tbody></table></div></section>"""
    return shell("Overview", "home", body)


def category_transactions_fragment(category_id: int, period: str, anchor_text: str) -> str:
    if period not in {"week", "month", "year", "all"}:
        period = "month"
    try:
        anchor = date.fromisoformat(anchor_text) if anchor_text else date.today()
    except ValueError:
        anchor = date.today()
    anchor = clamp_period_anchor(period, anchor)
    bounds = query_period(period, anchor)
    date_clause, date_params = ("", []) if bounds is None else (" AND t.transaction_date BETWEEN ? AND ?", list(bounds))
    with db() as connection:
        rows = connection.execute(
            f"""SELECT t.transaction_date,t.raw_description,t.amount_pence,a.account_name
                FROM transactions t JOIN categories c ON c.category_id=t.category_id
                JOIN accounts a ON a.account_id=t.account_id
                WHERE c.category_id=? AND c.kind='spending' AND t.amount_pence<0
                  AND t.review_required=0 {date_clause}
                ORDER BY t.transaction_date DESC,t.transaction_id DESC""",
            [category_id, *date_params],
        ).fetchall()
    if not rows:
        return '<p class="empty category-empty">No confirmed transactions for this category in the selected period.</p>'
    transactions = "".join(
        f'<tr><td>{esc(row["transaction_date"])}</td><td class="merchant">{esc(row["raw_description"])}</td>'
        f'<td>{esc(row["account_name"])}</td><td class="amount negative">{money_number(row["amount_pence"])}</td></tr>'
        for row in rows
    )
    return f'<div class="table-wrap category-table"><table aria-label="Transactions in category"><tbody>{transactions}</tbody></table></div>'


def _optional_int(raw: str) -> int | None:
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _optional_iso_date(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def transaction_page(params: dict[str, list[str]], notice: str = "") -> str:
    search = (params.get("q") or [""])[0].strip()
    category_id = _optional_int((params.get("category") or [""])[0].strip())
    account_id = _optional_int((params.get("account") or [""])[0].strip())
    date_from = _optional_iso_date((params.get("from") or [""])[0])
    date_to = _optional_iso_date((params.get("to") or [""])[0])
    if not date_from and not date_to:
        period_param = (params.get("period") or [""])[0].strip()
        if period_param in {"week", "month", "year"}:
            _p, _a, p_bounds, _lbl = _resolve_period(period_param, (params.get("date") or [""])[0])
            if p_bounds is not None:
                date_from, date_to = p_bounds
    parsed_page = _optional_int((params.get("page") or ["1"])[0].strip())
    page = max(1, parsed_page if parsed_page is not None else 1)
    where, values = [], []
    if search:
        where.append("(t.raw_description LIKE ? OR a.account_name LIKE ?)")
        values.extend([f"%{search}%", f"%{search}%"])
    if category_id is not None:
        where.append("t.category_id=?"); values.append(category_id)
    if account_id is not None:
        where.append("t.account_id=?"); values.append(account_id)
    if date_from:
        where.append("t.transaction_date>=?"); values.append(date_from)
    if date_to:
        where.append("t.transaction_date<=?"); values.append(date_to)
    clause = " WHERE " + " AND ".join(where) if where else ""
    with db() as connection:
        cats, accounts = categories(connection), connection.execute("SELECT account_id,account_name FROM accounts ORDER BY account_name").fetchall()
        total = connection.execute(f"SELECT COUNT(*) FROM transactions t JOIN accounts a ON a.account_id=t.account_id{clause}", values).fetchone()[0]
        rows = connection.execute(
            f"""SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,t.category_id,t.review_required,
                       t.category_source,c.name AS category,a.account_name
                FROM transactions t LEFT JOIN categories c ON c.category_id=t.category_id
                JOIN accounts a ON a.account_id=t.account_id {clause}
                ORDER BY t.transaction_date DESC,t.transaction_id DESC LIMIT ? OFFSET ?""",
            values + [PAGE_SIZE, (page-1)*PAGE_SIZE],
        ).fetchall()
    cat_options = category_options_html(
        cats, category_id, empty_option="All categories"
    )
    acc_options = '<option value="">All accounts</option>' + "".join(f'<option value="{a["account_id"]}" {"selected" if account_id==a["account_id"] else ""}>{esc(a["account_name"])}</option>' for a in accounts)
    base: dict[str, object] = {}
    if search: base["q"] = search
    if category_id is not None: base["category"] = str(category_id)
    if account_id is not None: base["account"] = str(account_id)
    if date_from: base["from"] = date_from
    if date_to: base["to"] = date_to
    return_params = dict(base)
    if page > 1:
        return_params["page"] = str(page)
    return_to = "/transactions" + ("?" + urlencode(return_params) if return_params else "")
    rows_html = []
    for r in rows:
        state = "Needs review" if r["review_required"] or not r["category"] else r["category_source"].replace("_", " ")
        selector = category_select_html(cats, r["category_id"], attributes="data-category-select", required=True)
        editor = category_edit_form(r["transaction_id"], selector, return_to, button_class="tiny-button")
        rows_html.append(f'''<tr data-transaction-row="{r["transaction_id"]}"><td>{esc(r["transaction_date"])}</td><td class="merchant">{esc(r["raw_description"])}</td><td>{esc(r["account_name"])}</td><td class="tx-status"><span class="pill {"pill-warn" if r["review_required"] else ""}">{esc(state)}</span></td><td class="amount {"negative" if r["amount_pence"]<0 else "positive"}">{money_number(r["amount_pence"])}</td><td>{editor}</td></tr>''')
    pages = max(1, (total+PAGE_SIZE-1)//PAGE_SIZE)
    previous = f'<a class="button button-quiet" href="/transactions?{urlencode(base|{"page":page-1})}">← Previous</a>' if page>1 else ""
    next_link = f'<a class="button button-quiet" href="/transactions?{urlencode(base|{"page":page+1})}">Next →</a>' if page<pages else ""
    body = f'''<div class="page-head"><h1>Transactions <small>/{total}</small></h1><form method="post" action="/reclassify"><button class="button" type="submit">Reclassify pending</button></form></div>
      <section class="panel filter-panel"><form class="filters" method="get"><input name="q" value="{esc(search)}" placeholder="Search" aria-label="Search transactions"><input type="date" name="from" value="{esc(date_from)}" aria-label="From date"><input type="date" name="to" value="{esc(date_to)}" aria-label="To date"><select class="category-select" name="category" aria-label="Filter by category">{cat_options}</select><select name="account" aria-label="Filter by account">{acc_options}</select><button class="button" type="submit">Filter</button><a class="button" href="/transactions">Reset</a></form></section>
      <section class="panel"><div class="table-wrap"><table class="wide"><thead><tr><th>Date</th><th>Description</th><th>Account</th><th>Status</th><th class="right">Amount (£)</th><th>Category</th></tr></thead><tbody>{''.join(rows_html) or '<tr><td colspan="6" class="empty">No results</td></tr>'}</tbody></table></div><div class="pager"><span>{page}/{pages}</span>{previous}{next_link}</div></section>'''
    return shell("Transactions", "transactions", body, notice)


def review_page(notice: str = "", period: str = "all", anchor_text: str = "") -> str:
    period, anchor, bounds, range_label = _resolve_period(period, anchor_text, default_period="all")
    filtered = bounds is not None
    date_clause, date_params = ("", []) if bounds is None else (" AND t.transaction_date BETWEEN ? AND ?", list(bounds))
    return_to = f"/review?period={period}&date={anchor.isoformat()}" if filtered else "/review"
    with db() as connection:
        cats = categories(connection)
        historical_labels: dict[tuple[str, int], dict[int, int]] = {}
        for example in connection.execute(
            "SELECT description_key,amount_pence,category_id FROM training_examples WHERE label_origin='manual'"
        ):
            key = review_group_key(example["description_key"], example["amount_pence"])
            labels = historical_labels.setdefault(key, {})
            labels[example["category_id"]] = labels.get(example["category_id"], 0) + 1
        rows = connection.execute(
            f"""SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,t.category_id,
                       t.category_source,t.classification_confidence,c.name AS category,a.account_name,
                       a.account_id
                FROM transactions t LEFT JOIN categories c ON c.category_id=t.category_id
                JOIN accounts a ON a.account_id=t.account_id
                WHERE (t.review_required=1 OR t.category_id IS NULL){date_clause}
                ORDER BY t.transaction_date DESC,t.transaction_id DESC""",
            date_params,
        ).fetchall()
        total_pending = (
            connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE review_required=1 OR category_id IS NULL"
            ).fetchone()[0]
            if filtered else len(rows)
        )
    exact_groups: dict[tuple[object, ...], list[sqlite3.Row]] = {}
    for row in rows:
        key = review_grouping_key(row) if row["category_source"] == "model" and row["category_id"] is not None else ("individual", row["transaction_id"])
        exact_groups.setdefault(key, []).append(row)

    # Fuzzy-group only when the model category and payment direction agree.
    # Merchant similarity is primary; a shared city lowers the name threshold
    # modestly, but cannot create a group on its own.
    grouped: dict[tuple[object, ...], list[sqlite3.Row]] = {}
    merchant_buckets: dict[tuple[object, ...], list[tuple[tuple[object, ...], list[sqlite3.Row]]]] = {}
    for key, members in exact_groups.items():
        if key[0] != "merchant":
            grouped[key] = members
            continue
        merchant_buckets.setdefault((key[3], key[2]), []).append((key, members))
    for (category_id, direction), merchants in merchant_buckets.items():
        clusters: list[list[tuple[tuple[object, ...], list[sqlite3.Row]]]] = []
        for merchant_group in sorted(merchants, key=lambda item: (-len(item[1]), str(item[0][1]))):
            representative = merchant_group[1][0]
            eligible = []
            for cluster in clusters:
                if all(review_merchant_groups_compatible(entry[1], merchant_group[1]) for entry in cluster):
                    cluster_rows = [entry[1][0] for entry in cluster]
                    score = min(review_merchant_similarity(representative["raw_description"], row["raw_description"]) for row in cluster_rows)
                    eligible.append((score, cluster))
            if eligible:
                max(eligible, key=lambda item: item[0])[1].append(merchant_group)
            else:
                clusters.append([merchant_group])
        for cluster in clusters:
            if len(cluster) == 1:
                key, members = cluster[0]
                grouped[key] = members
            else:
                name = str(cluster[0][0][1])
                fuzzy_key = ("merchant-similar", category_id, direction, name)
                grouped[fuzzy_key] = [row for _, members in cluster for row in members]

    repeated_groups = []
    individual_rows = []
    for key, members in grouped.items():
        predictions = {r["category_id"] for r in members if r["category_id"] is not None}
        complete_prediction = len(predictions) == 1 and all(r["category_id"] is not None for r in members)
        confidences = [r["classification_confidence"] for r in members]
        weakest = min((float(value) for value in confidences if value is not None), default=0.0)
        known_labels = historical_labels.get(review_group_key(members[0]["raw_description"], members[0]["amount_pence"]), {})
        known_categories = set(known_labels)
        history_conflicts = bool(known_categories and (len(known_categories) > 1 or not complete_prediction or not known_categories.issubset(predictions)))
        history_support = complete_prediction and len(known_categories) == 1 and next(iter(known_categories), None) in predictions and max(known_labels.values(), default=0) >= 2
        if not complete_prediction or history_conflicts:
            confidence_order = 2
        elif weakest >= 0.80 and history_support:
            confidence_order = 0
        elif weakest >= 0.55:
            confidence_order = 1
        else:
            confidence_order = 2
        if len(members) > 1:
            category_id = next(iter(predictions)) if complete_prediction else None
            row_html = []
            for row in members:
                selector = category_select_html(
                    cats, row["category_id"], aria_label=f'Category for {row["raw_description"]}',
                    attributes="data-category-select",
                )
                row_html.append(f'''<tr data-group-transaction="{row["transaction_id"]}"><td>{esc(row["transaction_date"])}</td><td>{esc(row["account_name"])}</td><td class="merchant">{esc(row["raw_description"])}</td><td class="amount">{money_number(row["amount_pence"])}</td><td class="group-row-actions"><form data-group-row-form data-transaction-id="{row["transaction_id"]}" data-predicted-category="{row["category_id"] or ""}"><input type="hidden" name="transaction_id" value="{row["transaction_id"]}">{selector}<button class="tiny-button" type="button" data-group-action="accept">Confirm</button><small class="save-state" aria-live="polite"></small></form></td></tr>''')
            can_accept_group = all(r["category_source"] == "model" and r["category_id"] is not None for r in members) and len(members) <= 500
            bulk_button = (f'<button class="button" type="button" data-group-bulk>Confirm all</button>' if can_accept_group else "")
            bulk_selector = category_select_html(cats, category_id, aria_label="Category for the whole group", attributes="data-category-select")
            bulk_form = f'''<form class="group-bulk-change" data-group-bulk-change-form><span class="sr-only">Category for the whole group</span>{''.join(f'<input type="hidden" name="transaction_id" value="{r["transaction_id"]}">' for r in members)}{bulk_selector}<small class="save-state" aria-live="polite"></small></form>'''
            # Rank by estimated correctly reviewable transactions: confidence still
            # matters, while larger groups can surface when they offer more total value.
            confidence_weight = {0: 1.0, 1: 0.75, 2: 0.5}[confidence_order]
            review_value = confidence_weight * len(members)
            if key[0] == "merchant-similar":
                names = list(dict.fromkeys(review_group_title(row["raw_description"]) for row in members))
                group_title = f'{names[0]} + {len(names) - 1} similar'
                shared_locations = {review_location(row["raw_description"]) for row in members}
                if len(shared_locations) == 1 and next(iter(shared_locations)):
                    group_title += f' · {next(iter(shared_locations)).title()}'
            else:
                group_title = review_group_title(members[0]["raw_description"])
            repeated_groups.append((review_value, confidence_order, -len(members), f'''<details class="review-group" data-review-group><summary><span class="group-description">{esc(group_title)}</span><span class="group-count">{len(members)} transactions</span>{bulk_button}{bulk_form}</summary><div class="table-wrap"><table class="wide"><thead><tr><th>Date</th><th>Account</th><th>Description</th><th class="right">Amount (£)</th><th>Category</th></tr></thead><tbody>{''.join(row_html)}</tbody></table></div></details>'''))
        else:
            row = members[0]
            selector = category_select_html(cats, row["category_id"], attributes="data-category-select", required=True)
            editor = category_edit_form(row["transaction_id"], selector, return_to)
            individual_rows.append(f'''<tr data-transaction-row="{row["transaction_id"]}"><td>{esc(row["transaction_date"])}</td><td>{esc(row["account_name"])}</td><td class="merchant">{esc(row["raw_description"])}</td><td class="amount">{money_number(row["amount_pence"])}</td><td>{editor}</td></tr>''')
    repeated_groups.sort(key=lambda item: (-item[0], item[1], item[2]))
    empty_group_msg = f"No grouped transactions in {esc(range_label)}." if filtered else "No grouped transactions."
    empty_indiv_msg = f"Nothing to review in {esc(range_label)}." if filtered else "No individual transactions."
    group_html = "".join(item[3] for item in repeated_groups) or f'<p class="empty">{empty_group_msg}</p>'
    individual_html = ''.join(individual_rows) or f'<tr><td colspan="5" class="empty">{empty_indiv_msg}</td></tr>'
    if filtered:
        count_suffix = f"/{len(rows)} waiting · {esc(range_label)}"
        suffix_attr = f' data-suffix=" · {esc(range_label)}"'
        show_all_label = f"Show all ({total_pending})" if total_pending != len(rows) else "Show all"
        header_action = f'<a class="button" href="/review" data-spa-link>{show_all_label}</a>'
    else:
        count_suffix = f"/{len(rows)} waiting"
        suffix_attr = ""
        header_action = ""
    body = f'''<div class="page-head"><h1>Review <small id="review-count" data-pending-count="{len(rows)}"{suffix_attr}>{count_suffix}</small></h1>{header_action}</div><section class="panel review-groups"><div class="panel-head"><h2>Grouped</h2></div><div class="review-group-list">{group_html}</div></section><section class="panel individual-review"><div class="panel-head"><h2>Individual</h2></div><div class="table-wrap"><table class="wide"><thead><tr><th>Date</th><th>Account</th><th>Description</th><th class="right">Amount (£)</th><th>Category</th></tr></thead><tbody>{individual_html}</tbody></table></div></section>'''
    return shell("Review queue", "review", body, notice)


def imports_page(notice: str = "") -> str:
    INBOX.mkdir(parents=True, exist_ok=True); ARCHIVED.mkdir(parents=True, exist_ok=True); REJECTED.mkdir(parents=True, exist_ok=True)
    pending_files = [p for p in sorted(INBOX.iterdir()) if p.is_file() and not p.name.startswith(".")]
    rejected_files = [p for p in sorted(REJECTED.iterdir(), reverse=True)
                      if p.is_file() and not p.name.endswith(".error.txt")][:15]
    with db() as connection:
        imports = connection.execute("SELECT i.import_id,i.filename,i.imported_at,i.row_count,COUNT(CASE WHEN t.review_required=1 THEN 1 END) AS needs_review FROM imports i LEFT JOIN transactions t ON t.import_id=i.import_id GROUP BY i.import_id ORDER BY i.imported_at DESC LIMIT 30").fetchall()
    events = []
    if ACTIVITY.exists():
        try:
            with ACTIVITY.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                start = max(0, size - 16384)
                fh.seek(start)
                chunk = fh.read().decode("utf-8", errors="replace")
            lines = chunk.splitlines()
            if start > 0 and lines:
                lines = lines[1:]
            for line in lines[-8:]:
                if line.strip():
                    events.append(json.loads(line))
        except (OSError, json.JSONDecodeError):
            events = []
    inbox_rows = "".join(
        f'<tr><td>{esc(p.name)}</td><td>{"Waiting for download to finish" if p.suffix.casefold()==".csv" else "Only NatWest CSV files are processed; convert or remove this file"}</td><td><span class="pill {"pill-warn" if p.suffix.casefold()==".csv" else ""}">{"In inbox" if p.suffix.casefold()==".csv" else "Unsupported format"}</span></td></tr>'
        for p in pending_files
    )
    inbox_panel = (
        f'<section class="panel"><h2>Inbox</h2><div class="table-wrap"><table><thead><tr><th>File</th><th>Note</th><th>Status</th></tr></thead><tbody>{inbox_rows}</tbody></table></div></section>'
        if inbox_rows else ""
    )
    rejected_rows = []
    for path in rejected_files:
        error_path = path.with_suffix(path.suffix + ".error.txt")
        reason = error_path.read_text(encoding="utf-8", errors="replace").strip() if error_path.exists() else "Rejected; no detail recorded."
        rejected_rows.append(f'<tr><td>{esc(path.name)}</td><td class="reject-reason">{esc(reason)}</td></tr>')
    rejected_panel = (f'<section class="panel"><h2>Rejected</h2><div class="table-wrap"><table><thead><tr><th>File</th><th>Reason</th></tr></thead><tbody>{"".join(rejected_rows)}</tbody></table></div></section>'
                      if rejected_rows else "")
    import_rows = "".join(f'<tr><td>{esc(r["imported_at"])}</td><td class="merchant">{esc(r["filename"])}</td><td class="right amount">{r["row_count"]}</td><td class="right amount">{r["needs_review"]}</td></tr>' for r in imports) or '<tr><td colspan="4" class="empty">No statements imported yet.</td></tr>'
    activity = "".join(f'<li><b>{esc(e.get("event"))}</b> · {esc(e.get("filename") or "Coin service")} <small>{esc(e.get("at"))}</small></li>' for e in reversed(events)) or '<li class="empty">No activity recorded yet.</li>'

    bank_status = _bank_sync_snapshot()
    if bank_status.get("configured"):
        days_left = bank_status.get("days_until_expiry")
        valid_until = str(bank_status.get("valid_until") or "")[:10]
        if isinstance(days_left, int) and days_left <= 0:
            consent_pill = '<span class="pill pill-error">consent expired</span>'
        elif isinstance(days_left, int) and days_left <= 14:
            consent_pill = f'<span class="pill pill-warn">{days_left}d left · expires {esc(valid_until)}</span>'
        elif isinstance(days_left, int):
            consent_pill = f'<span class="pill">{days_left}d left · expires {esc(valid_until)}</span>'
        else:
            consent_pill = '<span class="pill">connected</span>'
        acct_rows_list = []
        for a in (bank_status.get("accounts") or []):
            err_code = a.get("last_error_code")
            acct_badge = f'<span class="pill pill-error">{esc(err_code)}</span>' if err_code else '<span class="pill">ok</span>'
            acct_rows_list.append(
                f'<tr><td>{esc(a.get("account_name") or a.get("display_name"))}</td>'
                f'<td>{esc(a.get("canonical_number") or a.get("account_number"))}</td>'
                f'<td>{esc(a.get("last_booked_date") or "—")}</td>'
                f'<td>{esc(_format_relative_age(a.get("last_success_at")))}</td>'
                f'<td>{acct_badge}</td></tr>'
            )
        acct_rows = "".join(acct_rows_list) or '<tr><td colspan="5" class="empty">No synced accounts recorded yet. Run Sync now to link NatWest accounts.</td></tr>'
        run_rows = "".join(
            f'<tr><td>{esc(str(r.get("started_at") or "")[:19].replace("T", " "))}</td>'
            f'<td>{esc(r.get("trigger"))}</td>'
            f'<td>{esc(r.get("status"))}</td>'
            f'<td class="right amount">{int(r.get("transactions_imported") or 0)}</td>'
            f'<td class="right amount">{int(r.get("duplicates_skipped") or 0)}</td>'
            f'<td class="reject-reason">{esc(r.get("error_summary") or "")}</td></tr>'
            for r in (bank_status.get("recent_runs") or [])
        ) or '<tr><td colspan="6" class="empty">No sync runs yet.</td></tr>'
        is_running = bool(bank_status.get("running"))
        sync_btn_label = '<span class="loading-spinner" aria-hidden="true"></span> Syncing…' if is_running else "Sync now"
        sync_btn_disabled = " disabled" if is_running else ""
        provider_label = str(bank_status.get("provider") or "Synci (SimpleFIN)")
        backfill_btn = (
            f'<form method="post" action="/bank-sync" data-bank-sync-form>'
            f'<input type="hidden" name="mode" value="backfill">'
            f'<button class="button button-quiet" type="submit" title="Scan the last 90 days for any missing transactions"{sync_btn_disabled}>Backfill</button></form>'
            if _active_bank_provider() == "synci" else ""
        )
        bank_panel = (
            f'<section class="panel" data-bank-sync-panel data-bank-provider="{esc(provider_label)}" data-bank-running="{"true" if is_running else "false"}">'
            f'<div class="panel-head"><div><h2>Bank sync</h2> {consent_pill}</div>'
            f'<div class="alert-actions"><form method="post" action="/bank-sync" data-bank-sync-form>'
            f'<button class="button" type="submit"{sync_btn_disabled}>{sync_btn_label}</button>'
            f'<small class="save-state" data-bank-sync-state aria-live="polite"></small></form>{backfill_btn}</div></div>'
            f'<div class="table-wrap"><table><thead><tr><th>Account</th><th>Number</th><th>Last booked</th><th>Last sync</th><th>Status</th></tr></thead><tbody>{acct_rows}</tbody></table></div>'
            f'<details class="sync-runs-detail"><summary>Recent sync runs</summary>'
            f'<div class="table-wrap"><table><thead><tr><th>Started (UTC)</th><th>Trigger</th><th>Status</th><th class="right">Imported</th><th class="right">Skipped</th><th>Note</th></tr></thead><tbody>{run_rows}</tbody></table></div>'
            f'</details>'
            f'</section>'
        )
    else:
        bank_panel = (
            '<section class="panel"><div class="panel-head"><h2>Bank sync</h2>'
            '<span class="pill">not connected</span></div>'
            '<small>Connect NatWest via <strong>synci.io</strong>, then run '
            '<code>./.venv/bin/python src/synci_sync.py claim</code>.</small></section>'
        )

    body = f'''<div class="page-head"><h1>Imports</h1><form method="post" action="/scan"><button class="button" type="submit">Scan inbox</button></form></div>{bank_panel}{inbox_panel}{rejected_panel}<section class="panel"><h2>History</h2><div class="table-wrap"><table><thead><tr><th>Imported</th><th>File</th><th class="right">Rows</th><th class="right">Review</th></tr></thead><tbody>{import_rows}</tbody></table></div></section><section class="panel"><h2>Activity</h2><ul class="activity">{activity}</ul></section>'''
    return shell("Imports", "imports", body, notice, bank_status=bank_status)


def tools_page(notice: str = "") -> str:
    with db() as connection:
        training_count = connection.execute("SELECT COUNT(*) FROM training_examples").fetchone()[0]
        manual_count = connection.execute("SELECT COUNT(*) FROM training_examples WHERE label_origin='manual'").fetchone()[0]
        pending_count = connection.execute("SELECT COUNT(*) FROM transactions WHERE review_required=1 OR category_id IS NULL").fetchone()[0]
        alert_settings = spending_alerts.get_settings(connection)
        recurring = spending_alerts.detect_recurring_payments(connection)
        spending_cats = [
            str(r["name"])
            for r in connection.execute(
                "SELECT name FROM categories WHERE kind='spending' AND name<>'Uncategorised' ORDER BY name"
            ).fetchall()
        ]
    target_pence = alert_settings.get("weekly_target_pence")
    target_value = f"{target_pence / 100:.2f}" if isinstance(target_pence, int) and target_pence > 0 else ""
    excluded_set = set(alert_settings.get("excluded_categories") or [])
    excluded_boxes = "".join(
        f'<label class="alert-chip"><input type="checkbox" name="excluded" value="{esc(name)}" '
        f'{"checked" if name in excluded_set else ""}><span>{esc(name)}</span></label>'
        for name in spending_cats
    )
    enabled_checked = " checked" if alert_settings.get("enabled") else ""
    apple_checked = " checked" if alert_settings.get("use_apple_model") else ""
    alerts_panel = (
        '<section class="panel spending-alerts-panel">'
        '<div class="panel-head"><h2>Spending alerts</h2>'
        '<button class="button" type="button" data-spending-alerts-preview>Preview this week</button></div>'
        '<form class="alerts-form" method="post" action="/spending-alerts/settings">'
        '<div class="alerts-row">'
        f'<label class="alerts-field"><span>Weekly target (£)</span>'
        f'<input type="number" name="weekly_target" min="1" step="0.01" value="{esc(target_value)}" placeholder="Optional"></label>'
        f'<label class="alerts-check"><input type="checkbox" name="enabled" value="1"{enabled_checked}><span>Evening notifications</span></label>'
        f'<label class="alerts-check"><input type="checkbox" name="use_apple_model" value="1"{apple_checked}><span>Apple on-device phrasing</span></label>'
        '<button class="button" type="submit">Save</button>'
        '</div>'
        f'<div class="alerts-excluded"><small>Exclude fixed categories</small><div class="alert-chips">{excluded_boxes}</div></div>'
        '</form>'
        '<div class="alerts-preview" data-spending-alerts-output hidden></div>'
        '</section>'
    )
    recurring_monthly_total = sum(int(item["amount_pence"]) for item in recurring)
    if recurring:
        rec_row_parts = []
        for item in recurring:
            delta_pence = int(item["delta_pence"])
            delta_html = ""
            if delta_pence:
                sign = "+" if delta_pence > 0 else "−"
                delta_html = f' <small class="recurring-delta">{sign}{money(abs(delta_pence))}</small>'
            rec_row_parts.append(
                f'<tr><td class="merchant">{esc(item["merchant"])}</td>'
                f'<td>{category_tag(str(item["category"]))}</td>'
                f'<td>{esc(item["last_date"])}</td>'
                f'<td class="amount">{money_number(-int(item["amount_pence"]))}{delta_html}</td></tr>'
            )
        rec_rows = "".join(rec_row_parts)
        recurring_body = (
            '<div class="table-wrap"><table>'
            '<thead><tr><th>Merchant</th><th>Category</th><th>Last</th><th class="right">Amount (£)</th></tr></thead>'
            f'<tbody>{rec_rows}</tbody></table></div>'
        )
    else:
        recurring_body = '<p class="empty">No recurring monthly payments detected yet.</p>'
    recurring_panel = (
        '<details class="panel recurring-panel">'
        f'<summary><span>Recurring payments</span><small>{len(recurring)} detected · {money(recurring_monthly_total)}/mo</small></summary>'
        f'{recurring_body}'
        '</details>'
    )
    body = f'''<div class="page-head"><h1>Tools</h1></div>{alerts_panel}{recurring_panel}<section class="panel tool-list"><div><b>Reclassify pending</b><small>{pending_count} rows · model uses {training_count} examples</small></div><form method="post" action="/reclassify"><button class="button" type="submit">Run</button></form></section><section class="panel tool-list"><div><b>Evaluate model</b><small>Chronological holdout report</small></div><form method="post" action="/evaluate"><button class="button" type="submit">Run</button></form></section><section class="panel tool-list"><div><b>Model errors</b><small>Review holdout misclassifications</small></div><a class="button" href="/model-errors">Open</a></section><section class="panel tool-list"><div><b>Training data</b><small>{manual_count} manually reviewed · {training_count} total</small></div><a class="button" href="/training">Browse</a></section>'''
    return shell("Tools", "tools", body, notice)


def training_page() -> str:
    with db() as connection:
        rows = connection.execute("""SELECT e.example_id,e.transaction_date,e.description,e.source_category,e.label_origin,e.reviewed_at,c.name AS category
          FROM training_examples e JOIN categories c ON c.category_id=e.category_id ORDER BY COALESCE(e.reviewed_at,'') DESC,e.example_id DESC LIMIT 120""").fetchall()
        total = connection.execute("SELECT COUNT(*) FROM training_examples").fetchone()[0]
    trs = "".join(f'<tr><td>{esc(r["transaction_date"] or "—")}</td><td class="merchant">{esc(r["description"])}</td><td>{category_tag(r["category"])}</td><td>{esc(r["label_origin"])}</td><td>{esc(r["reviewed_at"] or "—")}</td></tr>' for r in rows)
    body = f'<div class="page-head"><h1>Training <small>/{total:,}</small></h1><a class="button" href="/tools">Back</a></div><section class="panel"><div class="table-wrap"><table><thead><tr><th>Date</th><th>Description</th><th>Category</th><th>Source</th><th>Reviewed</th></tr></thead><tbody>{trs}</tbody></table></div></section>'
    return shell("Training data", "tools", body)


def error_review_page(notice: str = "") -> str:
    with db() as connection:
        try:
            errors, _, _, _, _, _ = classify_holdout(connection, 0.20, "raw")
        except ValueError as exc:
            return shell("Model errors", "tools", f'<div class="page-head"><h1>Model errors</h1><a class="button button-quiet" href="/tools">Back to tools</a></div><section class="panel"><p class="empty">{esc(exc)}</p></section>', notice)
        categories_list = categories(connection)
        recent = connection.execute(
            """SELECT d.decision_id,d.decided_at,e.example_id,e.transaction_date,e.description,e.amount_pence,
                      old.name AS previous_category,new.name AS chosen_category,
                      NOT EXISTS (SELECT 1 FROM error_review_decisions later
                                  WHERE later.example_id=d.example_id
                                    AND later.decision_id>d.decision_id
                                    AND later.undone_at IS NULL) AS can_undo
               FROM error_review_decisions d
               JOIN training_examples e ON e.example_id=d.example_id
               JOIN categories old ON old.category_id=d.previous_category_id
               JOIN categories new ON new.category_id=d.chosen_category_id
               WHERE d.undone_at IS NULL ORDER BY d.decision_id DESC LIMIT 15"""
        ).fetchall()
    error_rows = []
    for row, predicted, confidence in errors:
        predicted_id = next((c["category_id"] for c in categories_list if c["name"] == predicted), None)
        selector = category_select_html(
            categories_list, predicted_id, aria_label=f'Category for {row["description"]}',
            attributes=f'data-error-category="{row["example_id"]}"',
        )
        error_rows.append(f'''<tr data-error-row="{row["example_id"]}"><td>{esc(row["transaction_date"] or "—")}</td><td>{esc(row["account_name"] or "—")}</td><td class="merchant">{esc(row["description"])}</td><td class="amount">{money_number(row["amount_pence"])}</td><td>{category_tag(row["category"])}</td><td><form class="inline-edit error-review-form" data-error-review-form method="post" action="/model-errors"><input type="hidden" name="example_id" value="{row["example_id"]}"><small class="error-model-confidence">{confidence:.0%}</small>{selector}<button type="submit" class="tiny-button" name="action" value="correct">Confirm</button><small class="save-state" aria-live="polite"></small></form></td></tr>''')
    recent_rows = []
    for decision in recent:
        disabled = "" if decision["can_undo"] else "disabled title=\"Undo newer decisions for this transaction first\""
        recent_rows.append(f'''<tr data-decision-row="{decision["decision_id"]}"><td>{esc(decision["decided_at"])}</td><td>{esc(decision["transaction_date"] or "—")}</td><td class="merchant">{esc(decision["description"])}</td><td class="amount">{money_number(decision["amount_pence"])}</td><td>{category_tag(decision["previous_category"])} → {category_tag(decision["chosen_category"])}</td><td><form data-undo-form method="post" action="/undo-error-decision"><input type="hidden" name="decision_id" value="{decision["decision_id"]}"><button class="button" type="submit" {disabled}>Undo</button></form></td></tr>''')
    body = f'''<div class="page-head"><h1>Model errors <small id="error-count">/{len(errors)} to review</small></h1><a class="button button-quiet" href="/tools">Back to tools</a></div><section class="panel"><div class="table-wrap"><table class="wide error-table"><thead><tr><th>Date</th><th>Account</th><th>Description</th><th class="right">Value (£)</th><th>Label</th><th>Model</th></tr></thead><tbody id="error-rows">{''.join(error_rows) or '<tr id="no-errors"><td colspan="6" class="empty">No model errors to review</td></tr>'}</tbody></table></div></section><details class="panel error-history"><summary>Recent decisions</summary><div class="table-wrap"><table class="wide"><thead><tr><th>Decided</th><th>Date</th><th>Description</th><th class="right">Value (£)</th><th>Label change</th><th></th></tr></thead><tbody id="recent-decisions">{''.join(recent_rows) or '<tr class="no-decisions"><td colspan="6" class="empty">No recent decisions</td></tr>'}</tbody></table></div></details>'''
    return shell("Model errors", "tools", body, notice)


class Handler(BaseHTTPRequestHandler):
    server_version = "Coin/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        # Avoid writing search terms or local filenames to the terminal log.
        return

    def respond(self, content: str, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
        data = content.encode("utf-8")
        compressed = len(data) >= 1024 and "gzip" in self.headers.get("Accept-Encoding", "").casefold()
        if compressed:
            data = gzip.compress(data, compresslevel=1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        cache_control = (
            "private, max-age=300"
            if content_type.startswith(("text/css", "text/javascript"))
            else "no-store"
        )
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # WebKit can close a navigation after the user has switched pages.
            # The next request is independent; don't log a noisy traceback.
            return

    def respond_bytes(self, data: bytes, status: int = 200, content_type: str = "application/octet-stream", cache_control: str = "private, max-age=3600") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return

    def redirect(self, path: str) -> None:
        self.send_response(303)
        self.send_header("Location", path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def onboarding_page(self, error: str = "") -> str:
        error_html = (
            f'<section class="panel" role="alert"><h2>Setup could not finish</h2>'
            f'<p>{esc(error)}</p><p>Fix the issue, then try again.</p></section>'
            if error else ""
        )
        body = f'''<div class="page-head"><div><h1>Set up your local Coin</h1><p>Coin is ready to create a private database on this computer.</p></div></div>
        {error_html}<section class="panel"><h2>What setup does</h2><p>Creates an empty SQLite database and the folders used for statement imports and archives. It does not download, upload, or import any financial data.</p><p>Your database and statements stay on this computer. Import your own bank CSV statements after setup; do not copy somebody else's database if it contains their financial records.</p><form method="post" action="/setup"><button type="submit">Create my database</button></form></section>
        <section class="panel"><h2>After setup</h2><p>Coin will open its overview. Use the Imports page to add your own CSV statements. You can stop the app at any time with Ctrl-C in the terminal.</p></section>'''
        return shell("Set up Coin", "", body)

    def _validate_local_request(self, *, require_origin: bool) -> bool:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            self.respond("Forbidden", 403, "text/plain; charset=utf-8")
            return False
        host = (self.headers.get("Host") or "").strip()
        allowed_hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
        if host not in allowed_hosts:
            self.respond("Forbidden", 403, "text/plain; charset=utf-8")
            return False
        if not require_origin:
            return True
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            self.respond("Requests must come from the local Coin page.", 403, "text/plain; charset=utf-8")
            return False
        allowed_origins = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}", f"http://[::1]:{PORT}"}
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if origin in allowed_origins and urlparse(origin).netloc == host:
                return True
            self.respond("Requests must come from the local Coin page.", 403, "text/plain; charset=utf-8")
            return False
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            parsed_ref = urlparse(referer)
            ref_origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}"
            if ref_origin in allowed_origins and parsed_ref.netloc == host:
                return True
        self.respond("Requests must come from the local Coin page.", 403, "text/plain; charset=utf-8")
        return False

    def _setup_database(self) -> None:
        # Never run initialization over an existing DB.
        if DATABASE.exists():
            self.redirect("/")
            return
        setup_script = ROOT / "src" / "setup.py"
        if not setup_script.is_file():
            self.respond(self.onboarding_page("Setup command src/setup.py is not available."), 503)
            return
        try:
            result = subprocess.run(
                [sys.executable, str(setup_script)], cwd=ROOT,
                capture_output=True, text=True, timeout=90,
            )
            if result.returncode != 0 or not DATABASE.is_file():
                detail = (result.stderr or result.stdout or "Setup did not create the database.").strip()
                self.respond(self.onboarding_page(detail[-2000:]), 500)
                return
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.respond(self.onboarding_page(f"{type(exc).__name__}: {exc}"), 500)
            return
        for folder in (INBOX, ARCHIVED, REJECTED):
            folder.mkdir(parents=True, exist_ok=True)
        start_watcher()
        self.redirect("/")

    def do_GET(self) -> None:
        if not self._validate_local_request(require_origin=False):
            return
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if not DATABASE.is_file() and parsed.path not in {"/style.css", "/app.js", "/app-icon.png"}:
            self.respond(self.onboarding_page())
            return
        if parsed.path == "/style.css":
            css = ROOT / "src" / "style.css"
            self.respond(css.read_text(encoding="utf-8"), content_type="text/css; charset=utf-8")
        elif parsed.path == "/app.js":
            script = ROOT / "src" / "app.js"
            self.respond(script.read_text(encoding="utf-8"), content_type="text/javascript; charset=utf-8")
        elif parsed.path == "/app-icon.png":
            icon = ROOT / "public" / "app-icon.png"
            if icon.is_file():
                self.respond_bytes(icon.read_bytes(), content_type="image/png")
            else:
                self.respond("Not found", 404, "text/plain; charset=utf-8")
        elif parsed.path == "/":
            self.respond(dashboard((params.get("period") or ["month"])[0], (params.get("date") or [""])[0]))
        elif parsed.path == "/category-transactions":
            try:
                category_id = int((params.get("category_id") or [""])[0])
                fragment = category_transactions_fragment(category_id, (params.get("period") or ["month"])[0], (params.get("date") or [""])[0])
                self.respond(fragment)
            except (TypeError, ValueError):
                self.respond('<p class="empty category-empty">Invalid category.</p>', 400)
        elif parsed.path == "/transactions":
            self.respond(transaction_page(params))
        elif parsed.path == "/review":
            period = (params.get("period") or ["all"])[0]
            anchor_text = (params.get("date") or [""])[0]
            with db() as connection:
                exact_matches = apply_exact_training_matches(connection)
                merchant_matches = apply_merchant_training_matches(connection)
                auto_matches = apply_high_confidence_model_matches(connection)
                signature = _review_cache_signature(connection)
            count = exact_matches + merchant_matches + auto_matches
            parts = []
            if exact_matches + merchant_matches:
                parts.append(f"{exact_matches + merchant_matches} matched training data")
            if auto_matches:
                parts.append(f"{auto_matches} auto-categorised (≥{int(AUTO_APPROVE_CONFIDENCE * 100)}%)")
            notice = ("Automatically resolved " + ", ".join(parts) + ".") if parts else ""
            if period == "all":
                global _review_page_cache_signature, _review_page_cache_html
                with _review_page_cache_lock:
                    if not count and signature == _review_page_cache_signature:
                        page = _review_page_cache_html
                    else:
                        page = review_page(notice)
                        _review_page_cache_signature = signature
                        _review_page_cache_html = page
            else:
                page = review_page(notice, period, anchor_text)
            self.respond(page)
        elif parsed.path == "/imports":
            self.respond(imports_page())
        elif parsed.path == "/bank-sync/status":
            self.respond(json.dumps(_bank_sync_snapshot()), content_type="application/json; charset=utf-8")
        elif parsed.path == "/tools":
            self.respond(tools_page())
        elif parsed.path == "/training":
            self.respond(training_page())
        elif parsed.path == "/model-errors":
            self.respond(error_review_page())
        else:
            self.respond(shell("Not found", "", '<section class="panel"><h1>Page not found</h1><a href="/">Return to overview</a></section>'), 404)

    def do_POST(self) -> None:
        if not self._validate_local_request(require_origin=True):
            return
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.respond("Invalid Content-Length.", 400, "text/plain; charset=utf-8")
            return
        if length < 0:
            self.respond("Invalid Content-Length.", 400, "text/plain; charset=utf-8")
            return
        if length > 200_000:
            self.respond("Request body too large.", 413, "text/plain; charset=utf-8")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)
        try:
            if parsed.path == "/setup":
                self._setup_database()
            elif not DATABASE.is_file():
                self.respond(self.onboarding_page(), 409)
            elif parsed.path == "/scan":
                results = scan_once()
                summary = ", ".join(f"{count} {name}" for name,count in results.items() if count)
                self.respond(imports_page("Inbox checked: " + (summary or "no stable CSV ready yet")))
            elif parsed.path == "/bank-sync":
                mode = (form.get("mode") or [""])[0].strip()
                started = _start_bank_sync(trigger="manual", backfill=(mode == "backfill"), force=(mode == "backfill"))
                if "application/json" in self.headers.get("Accept", ""):
                    self.respond(
                        json.dumps({"ok": True, "started": started, "running": True, "mode": mode or "sync"}),
                        content_type="application/json; charset=utf-8",
                    )
                else:
                    msg = (
                        ("90-day backfill started in the background." if mode == "backfill" else "Bank sync started in the background.")
                        if started
                        else "A bank sync is already running."
                    )
                    self.respond(imports_page(msg))
            elif parsed.path == "/bank-sync/alerts/dismiss":
                alert_key = (form.get("alert_key") or [""])[0].strip()
                if alert_key:
                    enable_banking.dismiss_alert(DATABASE, alert_key)
                    _invalidate_bank_status_cache()
                if "application/json" in self.headers.get("Accept", ""):
                    self.respond(json.dumps({"ok": True, "alert_key": alert_key}), content_type="application/json; charset=utf-8")
                else:
                    self.redirect("/imports")
            elif parsed.path == "/categorize":
                self._categorize(form)
            elif parsed.path == "/categorize-bulk":
                self._categorize_bulk(form)
            elif parsed.path == "/decline-suggestion":
                self._decline_suggestion(form)
            elif parsed.path == "/reclassify":
                self._reclassify()
            elif parsed.path == "/evaluate":
                result = subprocess.run([sys.executable, str(ROOT / "src" / "evaluate_classifier.py"), "--text-mode", "raw+direction"], cwd=ROOT, capture_output=True, text=True, timeout=90)
                output = result.stdout + ("\n" + result.stderr if result.stderr else "")
                body = f'<div class="page-title"><div><div class="eyebrow">LOCAL CLASSIFIER</div><h1>Evaluation results</h1><p>Chronological holdout · raw description with payment direction.</p></div><a class="button button-quiet" href="/tools">Back to tools</a></div><section class="panel"><pre class="eval-output">{esc(output[:30000])}</pre></section>'
                self.respond(shell("Evaluation", "tools", body))
            elif parsed.path == "/model-errors":
                self._save_error(form)
            elif parsed.path == "/spending-alerts/settings":
                self._save_spending_alert_settings(form)
            elif parsed.path == "/spending-alerts/preview":
                result = spending_alerts.evaluate_and_notify(DATABASE, dry_run=True)
                self.respond(json.dumps(result), content_type="application/json; charset=utf-8")
            elif parsed.path == "/undo-error-decision":
                self._undo_error_decision(form)
            else:
                self.respond("Not found", 404)
        except Exception as exc:
            # Keep a concise local application error; never log request form contents.
            if "application/json" in self.headers.get("Accept", ""):
                self.respond(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500, "application/json; charset=utf-8")
                return
            self.respond(shell("Action failed", "", f'<section class="panel"><div class="eyebrow">COULD NOT COMPLETE ACTION</div><h1>Please try again</h1><p>{esc(type(exc).__name__)}: {esc(exc)}</p><a href="/">Return to overview</a></section>'), 500)

    def _save_spending_alert_settings(self, form: dict[str, list[str]]) -> None:
        raw_target = (form.get("weekly_target") or [""])[0].strip().replace("£", "").replace(",", "")
        weekly_target_pence: int | None = None
        if raw_target:
            try:
                parsed = float(raw_target)
            except ValueError:
                parsed = 0.0
            if parsed > 0:
                weekly_target_pence = int(round(parsed * 100))
        enabled = "enabled" in form
        use_apple_model = "use_apple_model" in form
        excluded = [str(item).strip() for item in (form.get("excluded") or []) if str(item).strip()]
        with db() as connection:
            spending_alerts.save_settings(
                connection,
                enabled=enabled,
                weekly_target_pence=weekly_target_pence,
                excluded_categories=excluded,
                use_apple_model=use_apple_model,
            )
        self.respond(tools_page("Spending alert settings saved."))

    def _categorize(self, form: dict[str, list[str]]) -> None:
        transaction_id = int(form["transaction_id"][0])
        category_id = int(form["category_id"][0])
        with db() as connection:
            transaction = connection.execute(
                """SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,t.category_id,
                          a.account_name FROM transactions t JOIN accounts a USING(account_id) WHERE transaction_id=?""",
                (transaction_id,),
            ).fetchone()
            category = connection.execute("SELECT name FROM categories WHERE category_id=?", (category_id,)).fetchone()
            if not transaction or not category:
                raise ValueError("Transaction or category was not found")
            token = uuid.uuid4().hex
            cursor = connection.execute("INSERT INTO training_imports(filename,file_sha256,row_count) VALUES (?,?,0)",
                ("web-review-" + datetime.now().strftime("%Y%m%dT%H%M%S"), hashlib.sha256(token.encode()).hexdigest()))
            batch_id = cursor.lastrowid
            connection.commit()
            added = save_choice(connection, transaction, category_id, category[0], batch_id, 1)
            if not added:
                connection.execute("DELETE FROM training_imports WHERE training_import_id=?", (batch_id,))
        if "application/json" in self.headers.get("Accept", ""):
            self.respond(json.dumps({"ok": True, "transaction_id": transaction_id, "category": category[0]}), content_type="application/json; charset=utf-8")
        else:
            return_to = form.get("return_to", ["/review"])[0]
            parsed_return = urlparse(return_to)
            if parsed_return.path not in {"/review", "/transactions"} or parsed_return.netloc:
                return_to = "/review"
            self.redirect(return_to)

    def _categorize_bulk(self, form: dict[str, list[str]]) -> None:
        transaction_ids = [int(value) for value in form.get("transaction_id", [])]
        mode = form.get("mode", ["accept"])[0]
        requested_category_id = int(form["category_id"][0]) if mode == "change" and form.get("category_id", [""])[0] else None
        selected_category_ids = [int(value) for value in form.get("category_id", [])] if mode == "accept" else []
        if (mode not in {"accept", "change"}
                or (mode == "change" and requested_category_id is None)
                or (mode == "accept" and len(selected_category_ids) != len(transaction_ids))):
            raise ValueError("Choose a category for the whole group")
        if len(transaction_ids) < 2 or len(transaction_ids) > 500 or len(set(transaction_ids)) != len(transaction_ids):
            raise ValueError("The group selection is invalid")
        with db() as connection:
            placeholders = ",".join("?" for _ in transaction_ids)
            rows = connection.execute(
                f"""SELECT t.transaction_id,t.transaction_date,t.raw_description,t.amount_pence,
                           t.category_id,t.category_source,t.classification_confidence,a.account_name
                    FROM transactions t JOIN accounts a USING(account_id)
                    WHERE t.transaction_id IN ({placeholders})
                      AND (t.review_required=1 OR t.category_id IS NULL)""",
                transaction_ids,
            ).fetchall()
            if len(rows) != len(transaction_ids):
                raise ValueError("Some transactions in this group are no longer awaiting review")
            if not review_group_compatible(rows) or any(row["category_source"] not in {"model", "unreviewed"} for row in rows):
                raise ValueError("Only pending transactions from one review group can be confirmed together")
            category_names = {row[0]: row[1] for row in connection.execute("SELECT category_id,name FROM categories")}
            categories_to_apply = set(selected_category_ids) if mode == "accept" else {requested_category_id}
            if not categories_to_apply.issubset(category_names):
                raise ValueError("The selected category was not found")
            category_by_transaction = dict(zip(transaction_ids, selected_category_ids)) if mode == "accept" else {}

            connection.execute("BEGIN IMMEDIATE")
            try:
                token = uuid.uuid4().hex
                cursor = connection.execute(
                    "INSERT INTO training_imports(filename,file_sha256,row_count) VALUES (?,?,0)",
                    ("web-review-group-" + datetime.now().strftime("%Y%m%dT%H%M%S"), hashlib.sha256(token.encode()).hexdigest()),
                )
                batch_id = cursor.lastrowid
                added = 0
                for row in rows:
                    category_id = requested_category_id if mode == "change" else category_by_transaction[row["transaction_id"]]
                    category_name = category_names[category_id]
                    if add_or_update_training_example(connection, row, category_id, category_name, batch_id, added + 1):
                        added += 1
                    connection.execute(
                        "UPDATE transactions SET category_id=?,category_source='manual',review_required=0 WHERE transaction_id=?",
                        (category_id, row["transaction_id"]),
                    )
                if added:
                    connection.execute("UPDATE training_imports SET row_count=? WHERE training_import_id=?", (added, batch_id))
                else:
                    connection.execute("DELETE FROM training_imports WHERE training_import_id=?", (batch_id,))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        self.respond(json.dumps({"ok": True, "count": len(rows)}), content_type="application/json; charset=utf-8")

    def _decline_suggestion(self, form: dict[str, list[str]]) -> None:
        transaction_id = int(form["transaction_id"][0])
        with db() as connection:
            cursor = connection.execute(
                """UPDATE transactions SET category_id=NULL,category_source='unreviewed',
                       review_required=1,classification_confidence=NULL,classification_model=NULL
                   WHERE transaction_id=? AND (review_required=1 OR category_id IS NULL)""",
                (transaction_id,),
            )
            if not cursor.rowcount:
                raise ValueError("This transaction is no longer awaiting review")
        self.respond(json.dumps({"ok": True, "transaction_id": transaction_id}), content_type="application/json; charset=utf-8")

    def _reclassify(self) -> None:
        with db() as connection:
            exact_matches = apply_exact_training_matches(connection)
            merchant_matches = apply_merchant_training_matches(connection)
            rows = connection.execute("""SELECT t.transaction_id,t.raw_description,t.amount_pence
                FROM transactions t WHERE t.review_required=1 OR t.category_id IS NULL""").fetchall()
            try:
                model = train_from_database(connection)
            except TrainingDataUnavailableError as exc:
                suggestions = []
                training_notice = f" Model suggestions are not available yet: {exc}. Review transactions manually or import labelled history."
            else:
                cat_ids = {name: category_id for name, category_id in connection.execute("SELECT name,category_id FROM categories")}
                predictions = predict_many(model, [(r["raw_description"], r["amount_pence"]) for r in rows])
                suggestions = list(zip(predictions, (r["transaction_id"] for r in rows)))
                auto_approved = sum(1 for pred, _tx_id in suggestions if pred[1] >= AUTO_APPROVE_CONFIDENCE)
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany("""UPDATE transactions SET category_id=?,category_source='model',review_required=?,
                    classification_confidence=?,classification_model=? WHERE transaction_id=?""",
                    [(cat_ids[pred[0]], 0 if pred[1] >= AUTO_APPROVE_CONFIDENCE else 1, pred[1], MODEL_NAME, transaction_id) for pred, transaction_id in suggestions])
                connection.commit()
                training_notice = (
                    f" Auto-categorised {auto_approved} high-confidence row(s) (≥{int(AUTO_APPROVE_CONFIDENCE * 100)}%)."
                    if auto_approved else " Model suggestions remain in the review queue."
                )
        lookup_count = exact_matches + merchant_matches
        lookup_notice = f" Matched {lookup_count} transaction(s) to reviewed training data." if lookup_count else ""
        self.respond(review_page(f"Refreshed {len(suggestions)} pending model suggestions.{lookup_notice}{training_notice}"))

    def _save_error(self, form: dict[str, list[str]]) -> None:
        example_id = int(form["example_id"][0])
        action = form.get("action", [""])[0]
        with db() as connection:
            errors, *_ = classify_holdout(connection, 0.20, "raw")
            item = next((error for error in errors if error[0]["example_id"] == example_id), None)
            if item is not None:
                row = item[0]
                if action == "keep":
                    chosen_id = row["category_id"]
                elif action == "correct":
                    chosen_id = int(form["category_id"][0])
                elif action == "model":
                    chosen_id = connection.execute("SELECT category_id FROM categories WHERE name=?", (item[1],)).fetchone()[0]
                else:
                    raise ValueError("Choose keep, model, or set")
                category_name = connection.execute("SELECT name FROM categories WHERE category_id=?", (chosen_id,)).fetchone()[0]
                decision_id = record_label(connection, row, chosen_id)
            else:
                raise ValueError("This item is no longer in the current error list")
        if "application/json" in self.headers.get("Accept", ""):
            self.respond(json.dumps({"ok": True, "decision_id": decision_id,
                "example_id": example_id, "date": row["transaction_date"],
                "description": row["description"], "amount_pence": row["amount_pence"],
                "previous_category": row["category"], "chosen_category": category_name}),
                content_type="application/json; charset=utf-8")
        else:
            self.redirect("/model-errors")

    def _undo_error_decision(self, form: dict[str, list[str]]) -> None:
        decision_id = int(form["decision_id"][0])
        with db() as connection:
            decision = undo_label(connection, decision_id)
        if "application/json" in self.headers.get("Accept", ""):
            self.respond(json.dumps({"ok": True, "decision_id": decision_id,
                                     "example_id": decision["example_id"]}),
                         content_type="application/json; charset=utf-8")
        else:
            self.redirect("/model-errors")


def main() -> None:
    if DATABASE.is_file():
        for folder in (INBOX, ARCHIVED, REJECTED):
            folder.mkdir(parents=True, exist_ok=True)
        start_watcher()
        start_bank_sync_scheduler()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    print(f"Coin is running at http://127.0.0.1:{PORT}")
    print(f"Drop NatWest CSV statements into: {INBOX}")
    print("Keep this process running while you want the folder watcher active. Press Ctrl-C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Coin.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
