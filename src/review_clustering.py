#!/usr/bin/env python3
"""Merchant similarity and clustering helpers for transaction review grouping."""

from __future__ import annotations

import re
import sqlite3
from difflib import SequenceMatcher
from functools import lru_cache

from description_cleaner import clean_description
from import_natwest import normalise


_MERCHANT_NOISE = {
    "the", "ltd", "limited", "plc", "llp", "inc", "uk", "gb",
    "store", "stores", "market", "markets", "mkts", "s",
}


def review_group_key(description: str, amount_pence: int | None) -> tuple[str, int]:
    """Use the model's merchant cleanup plus payment direction as the review group key."""
    merchant = clean_description(description)
    direction = -1 if (amount_pence or 0) < 0 else 1 if (amount_pence or 0) > 0 else 0
    return normalise(merchant or description), direction


def review_group_title(description: str) -> str:
    return clean_description(description).title() or description


@lru_cache(maxsize=4096)
def review_location(description: str) -> str:
    """Extract the trailing place text commonly found in card statement descriptions."""
    if not re.match(r"^\s*\d{3,6}\s+\d{1,2}[A-Z]{3}\d{2}", description or "", flags=re.IGNORECASE):
        return ""
    parts = [part.strip() for part in (description or "").split(",") if part.strip()]
    if len(parts) < 2:
        return ""
    place = re.sub(r"\b(?:GB|UK|US|IE)\b", " ", parts[-1], flags=re.IGNORECASE)
    place = re.sub(r"\b\d+\b", " ", place)
    words = [
        word for word in re.findall(r"[A-Za-z]{3,}", place.casefold())
        if word not in {"online", "mobile", "internet", "telephone", "payment", "purchase", "contactless", "card"}
    ]
    return " ".join(words)


def review_grouping_key(row: sqlite3.Row) -> tuple[object, ...]:
    """Strict baseline: cleaned merchant, model category, and payment direction match."""
    direction = -1 if (row["amount_pence"] or 0) < 0 else 1 if (row["amount_pence"] or 0) > 0 else 0
    merchant = normalise(clean_description(row["raw_description"]) or row["raw_description"])
    return ("merchant", merchant, direction, row["category_id"])


@lru_cache(maxsize=4096)
def _merchant_features(description: str) -> tuple[str, frozenset[str]]:
    tokens = tuple(
        token for token in re.findall(r"[a-z0-9]+", clean_description(description).casefold())
        if token not in _MERCHANT_NOISE and not re.search(r"\d{3,}", token)
    )
    return " ".join(tokens), frozenset(tokens)


@lru_cache(maxsize=32768)
def _merchant_feature_similarity(
    left_name: str, left_tokens: tuple[str, ...], right_name: str, right_tokens: tuple[str, ...]
) -> float:
    if not left_name or not right_name:
        return 0.0
    left_set, right_set = set(left_tokens), set(right_tokens)
    token_overlap = len(left_set & right_set) / len(left_set | right_set)
    matcher = SequenceMatcher(None, left_name, right_name, autojunk=False)
    # quick_ratio is an upper bound for ratio(). Skip the more expensive matching
    # blocks calculation whenever the pair cannot reach even the lower threshold.
    if 0.7 * matcher.quick_ratio() + 0.3 * token_overlap < 0.55:
        return 0.0
    character_similarity = matcher.ratio()
    return 0.7 * character_similarity + 0.3 * token_overlap


def review_merchant_similarity(left: str, right: str) -> float:
    """Compare cleaned business names, discounting common legal and outlet suffixes."""
    left_name, left_set = _merchant_features(left)
    right_name, right_set = _merchant_features(right)
    left_key = (left_name, tuple(sorted(left_set)))
    right_key = (right_name, tuple(sorted(right_set)))
    if right_key < left_key:
        left_name, left_key, right_name, right_key = right_name, right_key, left_name, left_key
    return _merchant_feature_similarity(left_name, left_key[1], right_name, right_key[1])


def review_group_compatible(rows: list[sqlite3.Row]) -> bool:
    """Validate a group by category, payment direction, and merchant-name similarity."""
    if not rows:
        return False
    exact_keys = {review_grouping_key(row) for row in rows}
    if len(exact_keys) == 1:
        return True
    categories = {row["category_id"] for row in rows}
    directions = {-1 if (row["amount_pence"] or 0) < 0 else 1 if (row["amount_pence"] or 0) > 0 else 0 for row in rows}
    if len(categories) != 1 or None in categories or len(directions) != 1:
        return False
    for index, left in enumerate(rows):
        for right in rows[index + 1:]:
            if not review_pair_compatible(left, right):
                return False
    return True


def review_pair_compatible(left: sqlite3.Row, right: sqlite3.Row) -> bool:
    if left["category_id"] is None or left["category_id"] != right["category_id"]:
        return False
    left_direction = -1 if (left["amount_pence"] or 0) < 0 else 1 if (left["amount_pence"] or 0) > 0 else 0
    right_direction = -1 if (right["amount_pence"] or 0) < 0 else 1 if (right["amount_pence"] or 0) > 0 else 0
    if left_direction != right_direction:
        return False
    left_description = left["raw_description"]
    right_description = right["raw_description"]
    left_location = review_location(left_description)
    same_location = bool(left_location and left_location == review_location(right_description))
    threshold = 0.55 if same_location else 0.72
    return review_merchant_similarity(left_description, right_description) >= threshold


def review_merchant_groups_compatible(left: list[sqlite3.Row], right: list[sqlite3.Row]) -> bool:
    """Compare merchant clusters conservatively when each exact merchant spans places."""
    if not left or not right:
        return False
    left_description = left[0]["raw_description"]
    right_description = right[0]["raw_description"]
    left_location = review_location(left_description)
    same_location = (
        bool(left_location)
        and all(review_location(row["raw_description"]) == left_location for row in left)
        and all(review_location(row["raw_description"]) == left_location for row in right)
    )
    threshold = 0.55 if same_location else 0.72
    return review_merchant_similarity(left_description, right_description) >= threshold
