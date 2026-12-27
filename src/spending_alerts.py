#!/usr/bin/env python3
"""Deterministic weekly & monthly spending diagnostics with anti-nag gating and on-device Apple narration."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import bank_sync_core as bsc
from description_cleaner import clean_description


ROOT = bsc.ROOT
DEFAULT_DATABASE = bsc.DEFAULT_DATABASE
NARRATOR_BIN = ROOT / "macos" / "narrator" / ".build" / "coin-narrator"
DEFAULT_EXCLUDED_CATEGORIES = ("Rent",)
MAX_ALERTS_PER_WEEK = 2
MIN_COOLDOWN_HOURS = 48
EVENING_HOUR_START = 18
EVENING_HOUR_END = 23
UNREVIEWED_MAX_RATIO = 0.35
UNREVIEWED_MIN_PENCE = 3000  # £30
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
SHORT_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass
class SpendingSignal:
    signal_type: str
    severity: float
    facts: dict[str, str]
    allowed_amounts_pence: set[int]
    fallback_title: str
    fallback_body: str


def _fmt_gbp(pence: int, *, decimals: bool = False) -> str:
    value = pence / 100.0
    if decimals:
        return f"£{value:,.2f}"
    if pence % 100 == 0:
        return f"£{int(round(value)):,}"
    return f"£{round(value):,}"


def _iso_week_key(dt: date) -> str:
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_start(dt: date) -> date:
    return dt - timedelta(days=dt.weekday())


def _median(values: list[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


def _iqr(values: list[float]) -> float:
    if len(values) < 4:
        return 0.0
    sorted_vals = sorted(values)
    mid = len(sorted_vals) // 2
    lower = sorted_vals[:mid]
    upper = sorted_vals[mid + (len(sorted_vals) % 2):]
    return float(statistics.median(upper) - statistics.median(lower))


def _pretty_merchant(description: str) -> str:
    cleaned = clean_description(description or "").strip()
    if not cleaned:
        return "Unknown merchant"
    return cleaned.title()[:40]


def ensure_alert_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS spending_alert_settings (
            id                       INTEGER PRIMARY KEY CHECK (id = 1),
            enabled                  INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            weekly_target_pence      INTEGER CHECK (weekly_target_pence IS NULL OR weekly_target_pence > 0),
            excluded_categories_json TEXT NOT NULL DEFAULT '["Rent"]',
            use_apple_model          INTEGER NOT NULL DEFAULT 1 CHECK (use_apple_model IN (0, 1)),
            updated_at               TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT OR IGNORE INTO spending_alert_settings
            (id, enabled, weekly_target_pence, excluded_categories_json, use_apple_model)
        VALUES (1, 1, NULL, '["Rent"]', 1);
        CREATE TABLE IF NOT EXISTS spending_alert_history (
            alert_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            iso_week     TEXT NOT NULL,
            signal_type  TEXT NOT NULL,
            severity     REAL NOT NULL,
            title        TEXT NOT NULL,
            body         TEXT NOT NULL,
            narrator     TEXT NOT NULL,
            facts_json   TEXT NOT NULL,
            sent_at      TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS spending_alert_history_week_idx
            ON spending_alert_history(iso_week, sent_at DESC);
        """
    )


def get_settings(connection: sqlite3.Connection) -> dict[str, object]:
    ensure_alert_tables(connection)
    row = connection.execute(
        """SELECT enabled, weekly_target_pence, excluded_categories_json, use_apple_model, updated_at
           FROM spending_alert_settings WHERE id = 1"""
    ).fetchone()
    if row is None:
        return {
            "enabled": True,
            "weekly_target_pence": None,
            "excluded_categories": list(DEFAULT_EXCLUDED_CATEGORIES),
            "use_apple_model": True,
            "updated_at": None,
        }
    try:
        excluded = json.loads(row[2] or "[]")
        if not isinstance(excluded, list):
            excluded = list(DEFAULT_EXCLUDED_CATEGORIES)
    except json.JSONDecodeError:
        excluded = list(DEFAULT_EXCLUDED_CATEGORIES)
    return {
        "enabled": bool(row[0]),
        "weekly_target_pence": int(row[1]) if row[1] is not None else None,
        "excluded_categories": [str(item) for item in excluded if str(item).strip()],
        "use_apple_model": bool(row[3]),
        "updated_at": row[4],
    }


def save_settings(
    connection: sqlite3.Connection,
    *,
    enabled: bool,
    weekly_target_pence: int | None,
    excluded_categories: list[str],
    use_apple_model: bool,
) -> dict[str, object]:
    ensure_alert_tables(connection)
    target = int(weekly_target_pence) if (weekly_target_pence is not None and int(weekly_target_pence) > 0) else None
    clean_excluded = sorted({str(c).strip() for c in excluded_categories if str(c).strip()})
    connection.execute(
        """UPDATE spending_alert_settings
           SET enabled = ?,
               weekly_target_pence = ?,
               excluded_categories_json = ?,
               use_apple_model = ?,
               updated_at = CURRENT_TIMESTAMP
           WHERE id = 1""",
        (1 if enabled else 0, target, json.dumps(clean_excluded), 1 if use_apple_model else 0),
    )
    connection.commit()
    return get_settings(connection)


def recent_history(connection: sqlite3.Connection, limit: int = 10) -> list[dict[str, object]]:
    ensure_alert_tables(connection)
    rows = connection.execute(
        """SELECT alert_id, iso_week, signal_type, severity, title, body, narrator, sent_at
           FROM spending_alert_history
           ORDER BY alert_id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [
        {
            "alert_id": int(r[0]),
            "iso_week": str(r[1]),
            "signal_type": str(r[2]),
            "severity": float(r[3]),
            "title": str(r[4]),
            "body": str(r[5]),
            "narrator": str(r[6]),
            "sent_at": str(r[7]),
        }
        for r in rows
    ]


def _load_spending_rows(
    connection: sqlite3.Connection,
    *,
    start_date: date,
    end_date: date,
    excluded_categories: set[str],
) -> list[dict[str, object]]:
    rows = connection.execute(
        """SELECT t.transaction_date, t.raw_description, -t.amount_pence AS amt_pence, c.name AS category
           FROM transactions t
           JOIN categories c ON c.category_id = t.category_id
           WHERE c.kind = 'spending'
             AND t.amount_pence < 0
             AND t.review_required = 0
             AND t.transaction_date BETWEEN ? AND ?
           ORDER BY t.transaction_date ASC""",
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    result: list[dict[str, object]] = []
    for r in rows:
        cat = str(r[3])
        if cat in excluded_categories:
            continue
        try:
            tx_dt = date.fromisoformat(str(r[0]))
        except ValueError:
            continue
        result.append({
            "date": tx_dt,
            "weekday": tx_dt.weekday(),
            "week": _week_start(tx_dt),
            "description": str(r[1]),
            "merchant": _pretty_merchant(str(r[1])),
            "merchant_key": clean_description(str(r[1]) or "").casefold() or str(r[1]).casefold(),
            "amount_pence": int(r[2]),
            "category": cat,
        })
    return result


def detect_recurring_payments(
    connection: sqlite3.Connection,
    *,
    today: date | None = None,
) -> list[dict[str, object]]:
    """Deterministically detect regular monthly spending charges and recent price changes."""
    ref_day = today or date.today()
    start_day = ref_day - timedelta(days=180)
    rows = _load_spending_rows(
        connection,
        start_date=start_day,
        end_date=ref_day,
        excluded_categories=set(),
    )
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in rows:
        key = str(row["merchant_key"])
        if key:
            grouped[key].append(row)

    results: list[dict[str, object]] = []
    recent_cutoff = ref_day - timedelta(days=45)
    for txs in grouped.values():
        if len(txs) < 2:
            continue
        txs.sort(key=lambda r: r["date"])
        dates = [r["date"] for r in txs]
        latest_date = dates[-1]
        if latest_date < recent_cutoff:
            continue
        gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        if not gaps:
            continue
        med_gap = _median([float(g) for g in gaps])
        if not (25.0 <= med_gap <= 35.0):
            continue
        in_window = sum(1 for g in gaps if 24 <= g <= 38)
        if (in_window / len(gaps)) < 0.75:
            continue
        amounts = [int(r["amount_pence"]) for r in txs]
        med_amt = _median([float(a) for a in amounts])
        latest_amt = amounts[-1]
        if med_amt < 100.0:
            continue
        tolerance = max(200.0, med_amt * 0.20)
        if abs(latest_amt - med_amt) > tolerance:
            continue
        prev_amt = amounts[-2]
        delta_pence = (latest_amt - prev_amt) if abs(latest_amt - prev_amt) >= 50 else 0
        latest = txs[-1]
        results.append({
            "merchant": str(latest["merchant"]),
            "category": str(latest["category"]),
            "amount_pence": latest_amt,
            "cadence": "monthly",
            "count": len(txs),
            "last_date": latest_date.isoformat(),
            "delta_pence": delta_pence,
        })

    results.sort(key=lambda item: int(item["amount_pence"]), reverse=True)
    return results


def _unreviewed_outflow_stats(connection: sqlite3.Connection, start_date: date, end_date: date) -> tuple[int, int]:
    row = connection.execute(
        """SELECT
               COALESCE(SUM(CASE WHEN review_required = 1 OR category_id IS NULL THEN -amount_pence ELSE 0 END), 0),
               COALESCE(SUM(-amount_pence), 0)
           FROM transactions
           WHERE amount_pence < 0
             AND transaction_date BETWEEN ? AND ?""",
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def detect_signals(
    connection: sqlite3.Connection,
    settings: dict[str, object],
    *,
    today: date | None = None,
) -> list[SpendingSignal]:
    """Run all deterministic weekly & monthly spending detectors and return ranked Signals."""
    ref_day = today or date.today()
    cur_week_start = _week_start(ref_day)
    cur_weekday = ref_day.weekday()  # 0=Mon .. 6=Sun
    target_pence = settings.get("weekly_target_pence")
    target = int(target_pence) if isinstance(target_pence, int) and target_pence > 0 else None
    excluded = set(settings.get("excluded_categories") or [])

    history_start = cur_week_start - timedelta(weeks=26)
    rows = _load_spending_rows(
        connection,
        start_date=history_start,
        end_date=ref_day,
        excluded_categories=excluded,
    )
    if not rows:
        return []

    cur_rows = [r for r in rows if r["week"] == cur_week_start]
    cur_wtd = sum(int(r["amount_pence"]) for r in cur_rows)

    # Group prior complete weeks (exclude current partial week)
    hist_week_totals: dict[date, int] = defaultdict(int)
    hist_week_wtd_by_day: dict[date, int] = defaultdict(int)
    hist_week_fri_sun: dict[date, int] = defaultdict(int)
    hist_cat_weeks: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    hist_small_counts: dict[date, int] = defaultdict(int)
    hist_merchant_counts: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    hist_days_seen: set[date] = set()

    for r in rows:
        wk = r["week"]
        if wk == cur_week_start:
            continue
        hist_days_seen.add(wk)
        amt = int(r["amount_pence"])
        hist_week_totals[wk] += amt
        if int(r["weekday"]) <= cur_weekday:
            hist_week_wtd_by_day[wk] += amt
        else:
            hist_week_fri_sun[wk] += amt
        hist_cat_weeks[str(r["category"])][wk] += amt
        if amt <= 1500:
            hist_small_counts[wk] += 1
        hist_merchant_counts[str(r["merchant_key"])][wk] += 1

    # Recent 26 completed weeks list (filled with zeros for weeks with no spend)
    all_completed_weeks = [cur_week_start - timedelta(weeks=i) for i in range(1, 27)]
    earliest_hist = min(hist_days_seen) if hist_days_seen else cur_week_start
    completed_weeks = [w for w in all_completed_weeks if w >= earliest_hist]
    recent_12_weeks = completed_weeks[:12]

    wtd_hist_samples = [float(hist_week_wtd_by_day.get(w, 0)) for w in completed_weeks]
    full_hist_samples = [float(hist_week_totals.get(w, 0)) for w in completed_weeks]
    fri_sun_samples = [float(hist_week_fri_sun.get(w, 0)) for w in completed_weeks]
    usual_wtd_pence = int(round(_median(wtd_hist_samples)))
    usual_full_pence = int(round(_median(full_hist_samples)))
    usual_fri_sun_pence = int(round(_median(fri_sun_samples)))

    # Empirical cumulative share by current weekday (fallback to linear if insufficient data)
    linear_share = (cur_weekday + 1) / 7.0
    if len(completed_weeks) >= 4 and usual_full_pence > 0 and usual_wtd_pence > 0:
        empirical_share = min(1.0, max(0.20, usual_wtd_pence / usual_full_pence))
    else:
        empirical_share = linear_share

    cur_by_cat: dict[str, int] = defaultdict(int)
    cur_merch_groups: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in cur_rows:
        cur_by_cat[str(r["category"])] += int(r["amount_pence"])
        cur_merch_groups[str(r["merchant_key"])].append(r)
    top_week_cat = max(cur_by_cat.items(), key=lambda kv: kv[1])[0] if cur_by_cat else ""
    top_week_cat_amt = int(cur_by_cat.get(top_week_cat, 0))
    top_week_merch_rows = max(
        cur_merch_groups.values(),
        key=lambda mr: sum(int(x["amount_pence"]) for x in mr),
        default=[],
    )
    top_week_merchant = str(top_week_merch_rows[0]["merchant"]) if top_week_merch_rows else ""

    signals: list[SpendingSignal] = []

    # 1. Day-of-week aware weekly pace / burn-rate
    near_or_over_limit = (
        cur_wtd >= int(target * 0.70)
        if target is not None
        else (len(completed_weeks) >= 4 and usual_wtd_pence > 0 and cur_wtd >= int(usual_wtd_pence * 1.35))
    )
    day_name = DAY_NAMES[cur_weekday]
    remaining_days = 6 - cur_weekday
    driver_note = f", mostly {top_week_cat}" if top_week_cat else ""
    driver_ease = " Worth keeping everyday spending lighter for the rest of the week."
    if cur_wtd > 0 and near_or_over_limit:
        projected = int(round(cur_wtd / empirical_share))
        if target is not None:
            pct = int(round(100.0 * cur_wtd / target))
            remaining = target - cur_wtd
            if cur_wtd >= target:
                over = cur_wtd - target
                sev = min(0.98, 0.78 + min(0.20, over / max(target, 1) * 0.4))
                facts: dict[str, str] = {
                    "day": day_name,
                    "spent_wtd": _fmt_gbp(cur_wtd),
                    "weekly_target": _fmt_gbp(target),
                    "over_by": _fmt_gbp(over),
                    "days_left": str(remaining_days),
                }
                allowed = {cur_wtd, target, over}
                if top_week_cat:
                    facts["main_driver_category"] = top_week_cat
                    allowed.add(top_week_cat_amt)
                if top_week_merchant:
                    facts["main_driver_merchant"] = top_week_merchant
                signals.append(SpendingSignal(
                    signal_type="weekly_pace",
                    severity=sev,
                    facts=facts,
                    allowed_amounts_pence=allowed,
                    fallback_title="Coin · Over for the week",
                    fallback_body=f"You have already gone over your weekly spending limit{driver_note}, so try to keep spending low for the rest of the week.",
                ))
            elif cur_wtd >= int(target * 0.75) and projected > int(target * 1.10):
                per_day = int(round(remaining / max(remaining_days, 1)))
                sev = min(0.88, 0.62 + max(0.0, (projected - target) / max(target, 1)) * 0.35)
                facts = {
                    "day": day_name,
                    "spent_wtd": _fmt_gbp(cur_wtd),
                    "weekly_target": _fmt_gbp(target),
                    "remaining": _fmt_gbp(remaining),
                    "days_left": str(remaining_days),
                    "projected_week": _fmt_gbp(projected),
                }
                allowed = {cur_wtd, target, projected, remaining, per_day}
                if top_week_cat:
                    facts["main_driver_category"] = top_week_cat
                    allowed.add(top_week_cat_amt)
                if top_week_merchant:
                    facts["main_driver_merchant"] = top_week_merchant
                signals.append(SpendingSignal(
                    signal_type="weekly_pace",
                    severity=sev,
                    facts=facts,
                    allowed_amounts_pence=allowed,
                    fallback_title="Coin · Moving fast",
                    fallback_body=(
                        f"Your spending is moving fast for a {day_name}{driver_note}, "
                        f"with {_fmt_gbp(remaining)} left to stay under your weekly limit."
                    ),
                ))
        elif len(completed_weeks) >= 4 and usual_wtd_pence > 0:
            if cur_wtd >= 6000 and cur_wtd > usual_wtd_pence * 1.55:
                ratio = cur_wtd / usual_wtd_pence
                sev = min(0.84, 0.55 + (ratio - 1.5) * 0.25)
                facts = {
                    "day": day_name,
                    "spent_wtd": _fmt_gbp(cur_wtd),
                    "usual_by_day": _fmt_gbp(usual_wtd_pence),
                    "projected_week": _fmt_gbp(projected),
                }
                allowed = {cur_wtd, usual_wtd_pence, projected}
                if top_week_cat:
                    facts["main_driver_category"] = top_week_cat
                    allowed.add(top_week_cat_amt)
                if top_week_merchant:
                    facts["main_driver_merchant"] = top_week_merchant
                signals.append(SpendingSignal(
                    signal_type="weekly_pace",
                    severity=sev,
                    facts=facts,
                    allowed_amounts_pence=allowed,
                    fallback_title="Coin · Heavier week",
                    fallback_body=f"Your spending is running ahead of a usual {day_name}{driver_note}, so it may be worth cutting back for the rest of the week.",
                ))

    # 2. Pre-weekend headroom (Thu/Fri only, target set, near limit)
    if near_or_over_limit and target is not None and cur_weekday in (3, 4) and len(completed_weeks) >= 4:
        remaining = target - cur_wtd
        if 0 < remaining < usual_fri_sun_pence * 0.75 and cur_wtd >= int(target * 0.55):
            facts = {
                "day": day_name,
                "remaining": _fmt_gbp(remaining),
                "usual_weekend": _fmt_gbp(usual_fri_sun_pence),
                "weekly_target": _fmt_gbp(target),
            }
            if top_week_cat:
                facts["main_driver_category"] = top_week_cat
            signals.append(SpendingSignal(
                signal_type="weekend_headroom",
                severity=0.66,
                facts=facts,
                allowed_amounts_pence={remaining, usual_fri_sun_pence, target, cur_wtd},
                fallback_title="Coin · Tight weekend",
                fallback_body=(
                    f"You only have {_fmt_gbp(remaining)} left before the weekend{driver_note}, "
                    "so it may help to keep weekend spending light."
                ),
            ))

    # 3. Category outlier (robust median + IQR, gated on near/over limit)
    best_cat_signal: SpendingSignal | None = None
    for cat, cat_wtd in (cur_by_cat.items() if near_or_over_limit else ()):
        if cat_wtd < 2500:
            continue
        hist_vals = [float(hist_cat_weeks[cat].get(w, 0)) for w in completed_weeks]
        if len(hist_vals) < 4:
            continue
        med = _median(hist_vals)
        iqr = _iqr(hist_vals)
        threshold = max(med + 1.5 * iqr, med * 2.0, 2500.0)
        if cat_wtd > threshold:
            excess_ratio = (cat_wtd - med) / max(med, 1000.0)
            sev = min(0.86, 0.52 + min(0.34, excess_ratio * 0.14))
            med_pence = int(round(med))
            cand = SpendingSignal(
                signal_type="category_outlier",
                severity=sev,
                facts={
                    "category": cat,
                    "category_wtd": _fmt_gbp(cat_wtd),
                    "usual_weekly": _fmt_gbp(med_pence),
                    "spent_wtd": _fmt_gbp(cur_wtd),
                },
                allowed_amounts_pence={cat_wtd, med_pence, cur_wtd},
                fallback_title=f"Coin · {cat}",
                fallback_body=(
                    f"{cat} has taken up a large share of your spending this week ({_fmt_gbp(cat_wtd)}), "
                    "so try to keep everyday spending low for the rest of the week."
                ),
            )
            if best_cat_signal is None or cand.severity > best_cat_signal.severity:
                best_cat_signal = cand
    if best_cat_signal is not None:
        signals.append(best_cat_signal)

    # 4. One-off vs everyday habit decomposition (gated on near/over limit)
    if near_or_over_limit and cur_rows and cur_wtd >= 6000:
        elevated = (
            (target is not None and cur_wtd >= int(target * 0.75))
            or (len(completed_weeks) >= 4 and usual_wtd_pence > 0 and cur_wtd >= int(usual_wtd_pence * 1.4))
        )
        if elevated:
            biggest = max(cur_rows, key=lambda r: int(r["amount_pence"]))
            big_amt = int(biggest["amount_pence"])
            rest_amt = cur_wtd - big_amt
            everyday_baseline = target * 0.65 if target is not None else max(usual_wtd_pence, 3500)
            if big_amt >= cur_wtd * 0.55 and rest_amt <= everyday_baseline * 1.1:
                signals.append(SpendingSignal(
                    signal_type="one_off_vs_habit",
                    severity=0.72,
                    facts={
                        "spent_wtd": _fmt_gbp(cur_wtd),
                        "largest_amount": _fmt_gbp(big_amt),
                        "largest_category": str(biggest["category"]),
                        "largest_merchant": str(biggest["merchant"]),
                        "everyday_spend": _fmt_gbp(rest_amt),
                    },
                    allowed_amounts_pence={cur_wtd, big_amt, rest_amt},
                    fallback_title="Coin · Mostly one-off",
                    fallback_body=(
                        f"Your week looks high because of one {biggest['category']} charge of {_fmt_gbp(big_amt)}, "
                        "while everyday spending is fine—just keep the rest of the week light."
                    ),
                ))

    # 5. Small-purchase frequency ("thousand cuts", gated on near/over limit)
    small_rows = [r for r in cur_rows if int(r["amount_pence"]) <= 1500]
    small_count = len(small_rows)
    small_total = sum(int(r["amount_pence"]) for r in small_rows)
    if near_or_over_limit and len(recent_12_weeks) >= 4 and small_count >= 6 and small_total >= 4000:
        med_small_count = _median([float(hist_small_counts.get(w, 0)) for w in recent_12_weeks])
        if small_count >= max(6.0, med_small_count * 1.8):
            signals.append(SpendingSignal(
                signal_type="small_spend_frequency",
                severity=0.61,
                facts={
                    "small_tx_count": str(small_count),
                    "usual_small_tx_count": str(int(round(med_small_count))),
                    "small_tx_total": _fmt_gbp(small_total),
                },
                allowed_amounts_pence={small_total, cur_wtd, 1500},
                fallback_title="Coin · Small stuff adding up",
                fallback_body=(
                    f"You have made {small_count} small purchases under £15 since Monday, "
                    "so it may help to pause quick buys for a couple of days."
                ),
            ))

    # 6. Repeat merchant creep (3+ visits this week, above baseline, gated on near/over limit)
    best_merch_signal: SpendingSignal | None = None
    for mkey, mrows in (cur_merch_groups.items() if near_or_over_limit else ()):
        if len(mrows) < 3:
            continue
        mtotal = sum(int(r["amount_pence"]) for r in mrows)
        if mtotal < 2500:
            continue
        med_visits = _median([float(hist_merchant_counts[mkey].get(w, 0)) for w in recent_12_weeks]) if recent_12_weeks else 0.0
        if len(mrows) > med_visits + 1.0:
            label = str(mrows[0]["merchant"])
            cand = SpendingSignal(
                signal_type="repeat_merchant",
                severity=0.58,
                facts={
                    "merchant": label,
                    "visits": str(len(mrows)),
                    "merchant_total": _fmt_gbp(mtotal),
                },
                allowed_amounts_pence={mtotal, cur_wtd},
                fallback_title=f"Coin · {label}",
                fallback_body=f"You have spent at {label} {len(mrows)} times already this week, so it may be worth skipping the next stop.",
            )
            if best_merch_signal is None or mtotal > max(best_merch_signal.allowed_amounts_pence or {0}):
                best_merch_signal = cand
    if best_merch_signal is not None:
        signals.append(best_merch_signal)

    # 7. Larger-scale monthly trend drift (multi-week streak OR 30-day drift vs prior 90 days)
    baseline_wk = target if target is not None else usual_full_pence
    if baseline_wk > 0 and len(completed_weeks) >= 3:
        over_streak = 0
        for wk in completed_weeks:
            if hist_week_totals.get(wk, 0) > baseline_wk:
                over_streak += 1
            else:
                break
        if over_streak >= 3:
            streak_avg = int(round(sum(hist_week_totals.get(w, 0) for w in completed_weeks[:over_streak]) / over_streak))
            label = "target" if target is not None else "usual"
            signals.append(SpendingSignal(
                signal_type="monthly_trend_drift",
                severity=0.76,
                facts={
                    "weeks_over": str(over_streak),
                    "average_week": _fmt_gbp(streak_avg),
                    "baseline_week": _fmt_gbp(baseline_wk),
                    "baseline_kind": label,
                },
                allowed_amounts_pence={streak_avg, baseline_wk},
                fallback_title="Coin · High-spend run",
                fallback_body=f"You have been over your spending {label} for {over_streak} weeks running, maybe cut back for a bit.",
            ))
    if len(completed_weeks) >= 12:
        cutoff_30 = ref_day - timedelta(days=30)
        cutoff_120 = ref_day - timedelta(days=120)
        last_30_rows = [r for r in rows if cutoff_30 < r["date"] <= ref_day]
        prev_90_rows = [r for r in rows if cutoff_120 < r["date"] <= cutoff_30]
        last_30_total = sum(int(r["amount_pence"]) for r in last_30_rows)
        prev_30_avg = int(round(sum(int(r["amount_pence"]) for r in prev_90_rows) / 3.0))
        if prev_30_avg > 0 and last_30_total >= prev_30_avg * 1.25 and (last_30_total - prev_30_avg) >= 15000:
            last_30_cat: Counter[str] = Counter()
            prev_90_cat: Counter[str] = Counter()
            for r in last_30_rows:
                last_30_cat[str(r["category"])] += int(r["amount_pence"])
            for r in prev_90_rows:
                prev_90_cat[str(r["category"])] += int(r["amount_pence"])
            top_cat = max(
                last_30_cat.keys(),
                key=lambda c: last_30_cat[c] - (prev_90_cat[c] / 3.0),
                default="",
            )
            top_cat_amt = int(last_30_cat.get(top_cat, 0))
            if not any(s.signal_type == "monthly_trend_drift" for s in signals):
                signals.append(SpendingSignal(
                    signal_type="monthly_trend_drift",
                    severity=0.70,
                    facts={
                        "last_30_days": _fmt_gbp(last_30_total),
                        "prior_30_avg": _fmt_gbp(prev_30_avg),
                        "top_category": top_cat,
                        "top_category_30d": _fmt_gbp(top_cat_amt),
                    },
                    allowed_amounts_pence={last_30_total, prev_30_avg, top_cat_amt},
                    fallback_title="Coin · Spending drifting up",
                    fallback_body=(
                        "Your spending over the last month has crept above your usual pace"
                        + (f", mostly from {top_cat}, so it may be worth cutting back for a bit." if top_cat else ", so it may be worth cutting back for a bit.")
                    ),
                ))

    # 8. New habit detector (absent prior 180d, 3+ times in last 30d)
    cutoff_30 = ref_day - timedelta(days=30)
    cutoff_210 = ref_day - timedelta(days=210)
    prior_merchants = {str(r["merchant_key"]) for r in rows if cutoff_210 <= r["date"] <= cutoff_30}
    recent_new: dict[str, list[dict[str, object]]] = defaultdict(list)
    for r in rows:
        if r["date"] > cutoff_30 and str(r["merchant_key"]) not in prior_merchants:
            recent_new[str(r["merchant_key"])].append(r)
    if near_or_over_limit and recent_new and len(completed_weeks) >= 8:
        new_key, new_rows = max(recent_new.items(), key=lambda kv: sum(int(r["amount_pence"]) for r in kv[1]))
        new_total = sum(int(r["amount_pence"]) for r in new_rows)
        if len(new_rows) >= 3 and new_total >= 3000 and new_key:
            label = str(new_rows[0]["merchant"])
            signals.append(SpendingSignal(
                signal_type="new_habit",
                severity=0.48,
                facts={
                    "merchant": label,
                    "visits_30d": str(len(new_rows)),
                    "total_30d": _fmt_gbp(new_total),
                },
                allowed_amounts_pence={new_total},
                fallback_title="Coin · New habit",
                fallback_body=f"You have spent at {label} {len(new_rows)} times this month for the first time, worth checking if you want that to become a habit.",
            ))

    # 9. Quiet positive streak (Sunday only, short & simple)
    if cur_weekday == 6 and baseline_wk > 0:
        recent_wk_totals = [cur_wtd] + [hist_week_totals.get(w, 0) for w in completed_weeks]
        under_streak = 0
        for tot in recent_wk_totals:
            if tot <= baseline_wk:
                under_streak += 1
            else:
                break
        if under_streak >= 2:
            label = "target" if target is not None else "usual"
            signals.append(SpendingSignal(
                signal_type="positive_streak",
                severity=0.35,
                facts={
                    "weeks_under": str(under_streak),
                    "baseline_kind": label,
                    "this_week": _fmt_gbp(cur_wtd),
                },
                allowed_amounts_pence={cur_wtd, baseline_wk},
                fallback_title="Coin",
                fallback_body=f"You have stayed under your spending {label} for {under_streak} weeks in a row. Good going.",
            ))

    signals.sort(key=lambda s: s.severity, reverse=True)
    return signals


def _extract_gbp_amounts_pence(text: str) -> list[int]:
    matches = re.findall(r"£\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text or "")
    out: list[int] = []
    for raw in matches:
        try:
            out.append(int(round(float(raw.replace(",", "")) * 100)))
        except ValueError:
            continue
    return out


def validate_copy(title: str, body: str, signal: SpendingSignal) -> bool:
    t = (title or "").strip()
    b = (body or "").strip()
    if not t or not b:
        return False
    if len(t) > 48 or len(b) > 185:
        return False
    if "!" in t or "!" in b:
        return False
    # Anti-clutter guardrail: keep notifications conversational, not a wall of stats.
    stat_tokens = re.findall(r"(?:£\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?|[0-9]+%)", f"{t} {b}")
    if len(stat_tokens) > 3:
        return False
    # Guard against leaked prompt keys / snake_case and spreadsheet jargon.
    if "_" in t or "_" in b:
        return False
    combined_lower = f"{t} {b}".casefold()
    facts_lower = " ".join(str(v) for v in signal.facts.values()).casefold()
    for jargon in ("baseline", "vendor", "merchant", "category", "bill"):
        if re.search(rf"\b{re.escape(jargon)}\b", combined_lower) and not re.search(rf"\b{re.escape(jargon)}\b", facts_lower):
            return False
    # Guard against invented spending categories/topics not present in this signal's facts.
    for term in (
        "groceries", "utilities", "rent", "transport", "education",
        "going out", "retail", "activities", "medical", "holiday",
        "dining", "meals", "travel", "shopping", "takeaway", "coffee",
        "subscriptions", "clothes", "fuel", "eating out",
    ):
        if re.search(rf"\b{re.escape(term)}\b", combined_lower) and term not in facts_lower:
            return False
    mentioned = _extract_gbp_amounts_pence(f"{t} {b}")
    allowed = signal.allowed_amounts_pence
    for amt in mentioned:
        if not any(abs(amt - ok) <= 100 for ok in allowed):
            return False
    return True


def _run_apple_narrator(signal: SpendingSignal, *, timeout: float = 8.0) -> tuple[str, str] | None:
    if not NARRATOR_BIN.is_file():
        return None
    payload = json.dumps({
        "signal_type": signal.signal_type,
        "summary_facts": signal.facts,
        "tone_hint": "casual, conversational, dry, unemotional, light on numbers",
    })
    try:
        proc = subprocess.run(
            [str(NARRATOR_BIN)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    return (title, body) if title and body else None


def narrate_signal(
    signal: SpendingSignal,
    *,
    use_apple_model: bool = True,
    narrator_fn: Callable[[SpendingSignal], tuple[str, str] | None] | None = None,
) -> tuple[str, str, str]:
    """Return (title, body, narrator_used) with numeric fidelity guardrail."""
    # Keep streak and monthly drift deterministic to avoid small-model quirks/hallucinations.
    if use_apple_model and signal.signal_type not in ("positive_streak", "monthly_trend_drift"):
        fn = narrator_fn or _run_apple_narrator
        candidate = fn(signal)
        if candidate is not None and validate_copy(candidate[0], candidate[1], signal):
            return candidate[0], candidate[1], "apple_on_device"
    return signal.fallback_title, signal.fallback_body, "deterministic"


def evaluate_and_notify(
    database: Path = DEFAULT_DATABASE,
    *,
    scheduled: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    notify_fn: Callable[[str, str], None] = bsc.send_macos_notification,
    narrator_fn: Callable[[SpendingSignal], tuple[str, str] | None] | None = None,
) -> dict[str, object]:
    """Evaluate spending signals, apply anti-nag governor, narrate, and optionally notify."""
    if not database.is_file():
        return {"ok": False, "sent": False, "reason": "database_missing", "signals": []}

    now_dt = now or datetime.now().astimezone()
    today = now_dt.date()
    iso_week = _iso_week_key(today)
    cur_week_start = _week_start(today)

    with bsc.open_db(database) as connection:
        ensure_alert_tables(connection)
        settings = get_settings(connection)

        if scheduled and not dry_run:
            if not settings["enabled"]:
                return {"ok": True, "sent": False, "reason": "disabled", "signals": []}
            if not (EVENING_HOUR_START <= now_dt.hour <= EVENING_HOUR_END):
                return {"ok": True, "sent": False, "reason": "outside_evening_window", "signals": []}

        signals = detect_signals(connection, settings, today=today)
        unrev_pence, total_wtd_outflow = _unreviewed_outflow_stats(connection, cur_week_start, today)
        unreviewed_ratio = (unrev_pence / total_wtd_outflow) if total_wtd_outflow > 0 else 0.0

        week_rows = connection.execute(
            "SELECT signal_type, sent_at FROM spending_alert_history WHERE iso_week = ? ORDER BY alert_id DESC",
            (iso_week,),
        ).fetchall()
        sent_this_week = [str(r[0]) for r in week_rows]
        last_sent_row = connection.execute(
            "SELECT sent_at FROM spending_alert_history ORDER BY alert_id DESC LIMIT 1"
        ).fetchone()

        if scheduled and not dry_run:
            if total_wtd_outflow > 0 and unrev_pence >= UNREVIEWED_MIN_PENCE and unreviewed_ratio > UNREVIEWED_MAX_RATIO:
                return {"ok": True, "sent": False, "reason": "too_many_unreviewed", "signals": []}
            if len(sent_this_week) >= MAX_ALERTS_PER_WEEK:
                return {"ok": True, "sent": False, "reason": "weekly_cap_reached", "signals": []}
            if last_sent_row is not None:
                last_dt = bsc.parse_iso_dt(str(last_sent_row[0]))
                if last_dt is not None:
                    now_utc = now_dt.astimezone(bsc.utc_now().tzinfo)
                    if (now_utc - last_dt).total_seconds() < MIN_COOLDOWN_HOURS * 3600:
                        return {"ok": True, "sent": False, "reason": "cooldown_active", "signals": []}

        eligible = [s for s in signals if (dry_run or s.signal_type not in sent_this_week)]
        if not eligible:
            return {
                "ok": True,
                "sent": False,
                "reason": "no_signals",
                "settings": settings,
                "unreviewed_ratio": round(unreviewed_ratio, 2),
                "signals": [],
                "notification": None,
            }

        winner = eligible[0]
        title, body, narrator = narrate_signal(
            winner,
            use_apple_model=bool(settings["use_apple_model"]),
            narrator_fn=narrator_fn,
        )

        if not dry_run:
            sent_at = bsc.iso_utc(now_dt)
            connection.execute(
                """INSERT INTO spending_alert_history
                       (iso_week, signal_type, severity, title, body, narrator, facts_json, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    iso_week,
                    winner.signal_type,
                    winner.severity,
                    title,
                    body,
                    narrator,
                    json.dumps(winner.facts),
                    sent_at,
                ),
            )
            connection.commit()
            notify_fn(title, body)

        return {
            "ok": True,
            "sent": not dry_run,
            "reason": "sent" if not dry_run else "preview",
            "settings": settings,
            "unreviewed_ratio": round(unreviewed_ratio, 2),
            "signals": [
                {
                    "signal_type": s.signal_type,
                    "severity": round(s.severity, 2),
                    "facts": s.facts,
                    "fallback_title": s.fallback_title,
                    "fallback_body": s.fallback_body,
                }
                for s in signals
            ],
            "notification": {
                "signal_type": winner.signal_type,
                "title": title,
                "body": body,
                "narrator": narrator,
            },
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_prev = sub.add_parser("preview", help="Dry-run all detectors and preview the generated notification")
    p_prev.add_argument("--database", type=Path, default=DEFAULT_DATABASE)

    p_run = sub.add_parser("run", help="Evaluate and send notification if eligible")
    p_run.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    p_run.add_argument("--scheduled", action="store_true")

    p_status = sub.add_parser("status", help="Show current settings and recent alert history")
    p_status.add_argument("--database", type=Path, default=DEFAULT_DATABASE)

    args = parser.parse_args()
    db_path = args.database.expanduser().resolve()

    if args.action == "status":
        with bsc.open_db(db_path) as conn:
            print(json.dumps({
                "settings": get_settings(conn),
                "history": recent_history(conn),
                "narrator_built": NARRATOR_BIN.is_file(),
            }, indent=2))
        return 0

    result = evaluate_and_notify(
        db_path,
        scheduled=getattr(args, "scheduled", False),
        dry_run=(args.action == "preview"),
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
