"""Shared SQLite persistence helpers for collection and snapshot ingestion.

Keeping these functions here (adapter-free) guarantees that local collections
and externally ingested store snapshots apply the exact same URL safety filter,
SKU-rename URL fallback, ``first_seen``/``image_url`` preservation, FX
conversion, and ``run_store`` recording.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from switch_tracker.core.db import now_iso
from switch_tracker.core.models import RawListing, StoreConfig

if TYPE_CHECKING:
    from switch_tracker.fx.rates import FxService


def is_web_url(url: str) -> bool:
    """Only an http(s) link may become an href on the dashboard."""
    return urlsplit(url).scheme.lower() in ("http", "https")


def sync_store_table(conn: sqlite3.Connection, stores: Sequence[StoreConfig]) -> None:
    """Config is the source of truth; the store table is a projection of it."""
    conn.executemany(
        "INSERT INTO store (id, name, base_url, kind, currency, tier, enabled) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, base_url=excluded.base_url, "
        "kind=excluded.kind, currency=excluded.currency, tier=excluded.tier, "
        "enabled=excluded.enabled",
        [(s.id, s.name, s.base_url, str(s.kind), s.currency, s.tier, 1 if s.enabled else 0) for s in stores],
    )


def persist_listings(
    conn: sqlite3.Connection,
    run_id: int,
    store: StoreConfig,
    listings: Sequence[RawListing],
    *,
    fx: FxService | None = None,
    captured_at: str | None = None,
    manage_transaction: bool = True,
) -> int:
    """Upsert listings for ``store`` and append a price point for each one.

    ``first_seen`` is left alone on conflict so original discovery time is
    preserved. ``image_url`` is filled/refreshed when the new row carries a
    non-empty http(s) URL, and an empty/None ``image_url`` never wipes an
    existing one.
    """
    timestamp = captured_at or now_iso()
    saved = 0
    claimed_ids: set[int] = set()
    if manage_transaction:
        conn.execute("BEGIN")
    try:
        for item in listings:
            if not is_web_url(item.url):
                continue
            safe_image_url = item.image_url if item.image_url and is_web_url(item.image_url) else None
            existing_by_sku = conn.execute(
                "SELECT id FROM listing WHERE store_id = ? AND sku = ?",
                (store.id, item.sku),
            ).fetchone()
            existing_by_url = None
            if existing_by_sku is None:
                candidates = conn.execute(
                    "SELECT id FROM listing "
                    "WHERE store_id = ? AND url = ? AND region = ? "
                    "  AND platform = ? AND condition = ? "
                    "ORDER BY last_seen DESC, id DESC",
                    (store.id, item.url, str(item.region), str(item.platform), str(item.condition)),
                ).fetchall()
                existing_by_url = next((c for c in candidates if c["id"] not in claimed_ids), None)

            if existing_by_url is not None:
                row = conn.execute(
                    "UPDATE listing SET sku=?, raw_title=?, platform=?, condition=?, "
                    "image_url=COALESCE(NULLIF(TRIM(?), ''), image_url), "
                    "last_seen=? WHERE id=? RETURNING id",
                    (
                        item.sku,
                        item.title,
                        str(item.platform),
                        str(item.condition),
                        safe_image_url,
                        timestamp,
                        existing_by_url["id"],
                    ),
                ).fetchone()
            else:
                row = conn.execute(
                    "INSERT INTO listing (store_id, sku, url, raw_title, platform, region, "
                    "condition, image_url, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(store_id, sku) DO UPDATE SET url=excluded.url, "
                    "raw_title=excluded.raw_title, platform=excluded.platform, "
                    "region=excluded.region, condition=excluded.condition, "
                    "image_url=COALESCE(NULLIF(TRIM(excluded.image_url), ''), listing.image_url), "
                    "last_seen=excluded.last_seen RETURNING id",
                    (
                        store.id,
                        item.sku,
                        item.url,
                        item.title,
                        str(item.platform),
                        str(item.region),
                        str(item.condition),
                        safe_image_url,
                        timestamp,
                        timestamp,
                    ),
                ).fetchone()
            if row is None:
                continue
            claimed_ids.add(row["id"])

            inr, rate_date = (
                fx.to_inr(item.native_price, item.native_currency)
                if fx is not None
                else (item.native_price if item.native_currency == "INR" else None, None)
            )
            conn.execute(
                "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                "native_price, inr_price, fx_rate_date, in_stock) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    run_id,
                    timestamp,
                    item.native_currency,
                    item.native_price,
                    inr,
                    rate_date,
                    1 if item.in_stock else 0,
                ),
            )
            saved += 1
        if manage_transaction:
            conn.execute("COMMIT")
    except Exception:
        if manage_transaction:
            conn.execute("ROLLBACK")
        raise
    return saved


def record_store_run(
    conn: sqlite3.Connection,
    run_id: int,
    store_id: str,
    status: str,
    found: int,
    ms: int,
    detail: str | None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO run_store (run_id, store_id, status, listings_found, "
        "duration_ms, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, store_id, status, found, ms, detail),
    )
