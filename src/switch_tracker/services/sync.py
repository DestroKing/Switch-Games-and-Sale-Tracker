"""Store-scoped snapshot export and ingestion for local-to-VM sync.

Allows a local machine (e.g. a home Windows PC) to collect selected stores
(such as ``playasia`` and ``amazon_in``) and push their latest run outcomes and
listings into a remote VM's SQLite database without overwriting other stores,
game IDs, or watchlists.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from switch_tracker.core import db, matcher
from switch_tracker.core.db import now_iso
from switch_tracker.core.models import Condition, Platform, RawListing, Region, StoreConfig
from switch_tracker.core.persist import (
    is_web_url,
    persist_listings,
    record_store_run,
    sync_store_table,
)
from switch_tracker.events.writer import EventWriter

if TYPE_CHECKING:
    from switch_tracker.fx.rates import FxService

SCHEMA_VERSION = 1
DEFAULT_MAX_AGE_HOURS = 24.0
MAX_FUTURE_SKEW_MINUTES = 15
#: Cap decompressed snapshot size so malformed/compressed input cannot exhaust VM RAM.
MAX_SNAPSHOT_BYTES = 50 * 1024 * 1024
#: Upper bound on listings per store in a single snapshot to prevent spam/DoS.
MAX_LISTINGS_PER_STORE = 25_000
#: Standard EX_TEMPFAIL exit code used when the VM has an active run in progress.
EXIT_BUSY = 75

_MAX_SKU_LEN = 256
_MAX_TITLE_LEN = 512
_MAX_URL_LEN = 2048
_MAX_DETAIL_LEN = 1000

_VALID_STATUSES = frozenset({"ok", "partial", "failed"})
_GZIP_MAGIC = b"\x1f\x8b"


class SnapshotError(ValueError):
    """Raised when a snapshot payload is malformed, stale, or disallowed."""


@dataclass(frozen=True, slots=True)
class IngestResult:
    status: Literal["ok", "duplicate", "busy"]
    run_id: int | None
    stores_ingested: int = 0
    listings_saved: int = 0
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class _ParsedStorePayload:
    store_id: str
    status: str
    captured_at: str
    duration_ms: int
    detail: str | None
    listings: tuple[RawListing, ...]


def _parse_utc(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SnapshotError(f"{field} must be a non-empty ISO-8601 UTC timestamp")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise SnapshotError(f"invalid {field} timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        raise SnapshotError(f"{field} timestamp must include timezone (UTC): {value!r}")
    return dt.astimezone(UTC)


def _compute_idempotency_key(stores_meta: Sequence[Mapping[str, Any]]) -> str:
    canonical = json.dumps(stores_meta, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def export_snapshot(
    conn: sqlite3.Connection,
    store_ids: Sequence[str],
    *,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Export the latest run outcome and listings for ``store_ids`` from ``conn``.

    When ``run_id`` is given, reads each store's outcome from that specific run.
    Otherwise reads each store's most recent ``run_store`` row.
    """
    unique_ids = list(dict.fromkeys(s.strip() for s in store_ids if s.strip()))
    if not unique_ids:
        raise SnapshotError("at least one store id is required to export a snapshot")

    exported_stores: list[dict[str, Any]] = []
    key_parts: list[dict[str, Any]] = []

    for store_id in unique_ids:
        if run_id is not None:
            rs = conn.execute(
                """
                SELECT rs.run_id, rs.store_id, rs.status, rs.listings_found, rs.duration_ms,
                       rs.detail, COALESCE(r.finished_at, r.started_at) AS captured_at
                FROM run_store rs
                JOIN run r ON r.id = rs.run_id
                WHERE rs.store_id = ? AND rs.run_id = ?
                """,
                (store_id, run_id),
            ).fetchone()
        else:
            rs = conn.execute(
                """
                SELECT rs.run_id, rs.store_id, rs.status, rs.listings_found, rs.duration_ms,
                       rs.detail, COALESCE(r.finished_at, r.started_at) AS captured_at
                FROM run_store rs
                JOIN run r ON r.id = rs.run_id
                WHERE rs.store_id = ?
                ORDER BY rs.run_id DESC
                LIMIT 1
                """,
                (store_id,),
            ).fetchone()

        if rs is None:
            raise SnapshotError(
                f"no recorded run found for store {store_id!r}"
                + (f" in run {run_id}" if run_id is not None else "")
            )

        status = str(rs["status"])
        if status not in _VALID_STATUSES:
            raise SnapshotError(f"store {store_id!r} has non-syncable status {status!r}")

        source_run_id = int(rs["run_id"])
        captured_at = str(rs["captured_at"])
        listings_out: list[dict[str, Any]] = []

        if status in ("ok", "partial"):
            rows = conn.execute(
                """
                SELECT l.sku, l.url, l.raw_title, l.platform, l.region, l.condition, l.image_url,
                       pp.native_currency, pp.native_price, pp.in_stock
                FROM price_point pp
                JOIN listing l ON l.id = pp.listing_id
                WHERE pp.run_id = ? AND l.store_id = ?
                ORDER BY pp.id ASC
                """,
                (source_run_id, store_id),
            ).fetchall()
            for row in rows:
                listings_out.append(
                    {
                        "sku": str(row["sku"]),
                        "url": str(row["url"]),
                        "title": str(row["raw_title"]),
                        "platform": str(row["platform"]),
                        "region": str(row["region"]),
                        "condition": str(row["condition"]),
                        "image_url": row["image_url"],
                        "native_currency": str(row["native_currency"]),
                        "native_price": float(row["native_price"]),
                        "in_stock": bool(row["in_stock"]),
                    }
                )

        exported_stores.append(
            {
                "store_id": store_id,
                "source_run_id": source_run_id,
                "status": status,
                "captured_at": captured_at,
                "duration_ms": int(rs["duration_ms"] or 0),
                "detail": rs["detail"],
                "listings": listings_out,
            }
        )
        key_parts.append(
            {
                "store_id": store_id,
                "source_run_id": source_run_id,
                "status": status,
                "captured_at": captured_at,
                "count": len(listings_out),
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "idempotency_key": _compute_idempotency_key(key_parts),
        "exported_at": now_iso(),
        "stores": exported_stores,
    }


def dump_snapshot_bytes(payload: Mapping[str, Any], *, compress: bool = False) -> bytes:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if compress:
        return gzip.compress(raw)
    return raw


def load_snapshot_bytes(raw: bytes) -> dict[str, Any]:
    """Decode plain or gzipped JSON snapshot bytes with a decompressed size cap."""
    if not raw:
        raise SnapshotError("empty snapshot input")
    if raw[:2] == _GZIP_MAGIC:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                data = gz.read(MAX_SNAPSHOT_BYTES + 1)
        except OSError as exc:
            raise SnapshotError(f"invalid gzip snapshot: {exc}") from exc
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise SnapshotError(f"decompressed snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")
    else:
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise SnapshotError(f"snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")
        data = raw

    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"invalid JSON snapshot: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SnapshotError("snapshot root must be a JSON object")
    return parsed


def _url_matches_store(url: str, store: StoreConfig) -> bool:
    """Require ingested listing URLs to stay on the store's own domain."""
    if not is_web_url(url):
        return False
    item_host = (urlsplit(url).hostname or "").lower().rstrip(".")
    base_host = (urlsplit(store.base_url).hostname or "").lower().rstrip(".")
    if not item_host or not base_host:
        return False
    root = base_host[4:] if base_host.startswith("www.") else base_host
    return item_host == root or item_host.endswith("." + root)


def _parse_listing(store_id: str, raw: object, index: int) -> RawListing:
    if not isinstance(raw, Mapping):
        raise SnapshotError(f"{store_id}: listing[{index}] must be an object")
    sku = raw.get("sku")
    title = raw.get("title")
    url = raw.get("url")
    currency = raw.get("native_currency")
    price = raw.get("native_price")
    in_stock = raw.get("in_stock")
    image_url = raw.get("image_url")

    if not isinstance(sku, str) or not sku.strip() or len(sku) > _MAX_SKU_LEN or "\x00" in sku:
        raise SnapshotError(f"{store_id}: listing[{index}].sku is invalid")
    if not isinstance(title, str) or not title.strip() or len(title) > _MAX_TITLE_LEN or "\x00" in title:
        raise SnapshotError(f"{store_id}: listing[{index}].title is invalid")
    if not isinstance(url, str) or not url.strip() or len(url) > _MAX_URL_LEN or "\x00" in url:
        raise SnapshotError(f"{store_id}: listing[{index}].url is invalid")
    if not isinstance(currency, str) or not currency.strip() or len(currency) > 10 or "\x00" in currency:
        raise SnapshotError(f"{store_id}: listing[{index}].native_currency is invalid")
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        raise SnapshotError(f"{store_id}: listing[{index}].native_price must be a number")
    price_f = float(price)
    if not math.isfinite(price_f) or price_f < 0:
        raise SnapshotError(f"{store_id}: listing[{index}].native_price must be finite and >= 0")
    if not isinstance(in_stock, bool):
        raise SnapshotError(f"{store_id}: listing[{index}].in_stock must be a boolean")
    if image_url is not None and (
        not isinstance(image_url, str) or len(image_url) > _MAX_URL_LEN or "\x00" in image_url
    ):
        raise SnapshotError(f"{store_id}: listing[{index}].image_url is invalid")

    try:
        platform = Platform(str(raw.get("platform", "")))
    except ValueError as exc:
        raise SnapshotError(f"{store_id}: listing[{index}].platform is invalid") from exc
    try:
        region = Region(str(raw.get("region", "")))
    except ValueError as exc:
        raise SnapshotError(f"{store_id}: listing[{index}].region is invalid") from exc
    try:
        condition = Condition(str(raw.get("condition", Condition.NEW)))
    except ValueError as exc:
        raise SnapshotError(f"{store_id}: listing[{index}].condition is invalid") from exc

    cleaned_image_url = image_url.strip() if isinstance(image_url, str) and image_url.strip() else None
    if cleaned_image_url is not None and not is_web_url(cleaned_image_url):
        cleaned_image_url = None

    return RawListing(
        store_id=store_id,
        sku=sku.strip(),
        url=url.strip(),
        title=title.strip(),
        native_currency=currency.strip().upper(),
        native_price=price_f,
        in_stock=in_stock,
        platform=platform,
        region=region,
        condition=condition,
        image_url=cleaned_image_url,
    )


def _validate_payload(
    payload: Mapping[str, Any],
    *,
    store_by_id: Mapping[str, StoreConfig],
    allowed: frozenset[str],
    now: datetime,
    max_age_hours: float,
    force: bool,
) -> tuple[str, list[_ParsedStorePayload]]:
    version = payload.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise SnapshotError(f"unsupported schema_version {version!r} (expected {SCHEMA_VERSION})")

    if isinstance(max_age_hours, bool) or not math.isfinite(max_age_hours) or max_age_hours < 0:
        raise SnapshotError("max_age_hours must be a finite non-negative number")

    idem_key = payload.get("idempotency_key")
    if not isinstance(idem_key, str) or not idem_key.strip():
        raise SnapshotError("idempotency_key must be a non-empty string")
    idem_key = idem_key.strip()

    exported_dt = _parse_utc(payload.get("exported_at"), "exported_at")
    max_future = now + timedelta(minutes=MAX_FUTURE_SKEW_MINUTES)
    oldest_allowed = now - timedelta(hours=max_age_hours)
    if exported_dt > max_future:
        raise SnapshotError("exported_at is too far in the future")
    if not force and exported_dt < oldest_allowed:
        raise SnapshotError(f"snapshot is older than {max_age_hours:g}h (pass --force to override)")

    raw_stores = payload.get("stores")
    if not isinstance(raw_stores, list) or not raw_stores:
        raise SnapshotError("stores must be a non-empty list")

    parsed: list[_ParsedStorePayload] = []
    seen_stores: set[str] = set()
    for entry in raw_stores:
        if not isinstance(entry, Mapping):
            raise SnapshotError("each entry in stores must be an object")
        store_id = entry.get("store_id")
        if not isinstance(store_id, str) or not store_id.strip():
            raise SnapshotError("store_id must be a non-empty string")
        store_id = store_id.strip()
        if store_id in seen_stores:
            raise SnapshotError(f"duplicate store_id in snapshot: {store_id!r}")
        seen_stores.add(store_id)

        if store_id not in allowed:
            raise SnapshotError(f"store {store_id!r} is not in the ingest allowlist")
        if store_id not in store_by_id:
            raise SnapshotError(f"unknown store_id {store_id!r}")

        status = entry.get("status")
        if not isinstance(status, str) or status not in _VALID_STATUSES:
            raise SnapshotError(f"{store_id}: invalid status {status!r}")

        captured_dt = _parse_utc(entry.get("captured_at"), f"{store_id}.captured_at")
        if captured_dt > max_future:
            raise SnapshotError(f"{store_id}.captured_at is too far in the future")
        if not force and captured_dt < oldest_allowed:
            raise SnapshotError(
                f"{store_id}.captured_at is older than {max_age_hours:g}h (pass --force to override)"
            )
        captured_iso = captured_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        duration_ms = entry.get("duration_ms", 0)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            raise SnapshotError(f"{store_id}.duration_ms must be a non-negative integer")

        detail = entry.get("detail")
        if detail is not None and (
            not isinstance(detail, str) or len(detail) > _MAX_DETAIL_LEN or "\x00" in detail
        ):
            raise SnapshotError(f"{store_id}.detail is invalid")

        raw_listings = entry.get("listings", [])
        if not isinstance(raw_listings, list):
            raise SnapshotError(f"{store_id}.listings must be a list")
        if len(raw_listings) > MAX_LISTINGS_PER_STORE:
            raise SnapshotError(f"{store_id}.listings exceeds max allowed ({MAX_LISTINGS_PER_STORE})")

        listings: tuple[RawListing, ...] = ()
        if status in ("ok", "partial"):
            listings = tuple(_parse_listing(store_id, item, idx) for idx, item in enumerate(raw_listings))

        parsed.append(
            _ParsedStorePayload(
                store_id=store_id,
                status=status,
                captured_at=captured_iso,
                duration_ms=duration_ms,
                detail=detail,
                listings=listings,
            )
        )

    return idem_key, parsed


def ingest_snapshot(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
    *,
    stores: Sequence[StoreConfig],
    allow_stores: Sequence[str],
    fx: FxService | None = None,
    aliases: Mapping[str, str] | None = None,
    backup_dir: Path | None = None,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    force: bool = False,
    now: datetime | None = None,
) -> IngestResult:
    """Validate and ingest a store-scoped snapshot into ``conn``.

    Returns:
      - ``IngestResult(status="ok", ...)`` when ingested cleanly.
      - ``IngestResult(status="duplicate", ...)`` when ``idempotency_key`` was
        already ingested (no-op, no duplicate price points written).
      - ``IngestResult(status="busy", ...)`` when another run is currently
        active (``idx_run_active``), so the caller can retry later.
    """
    allowed = frozenset(s.strip() for s in allow_stores if s.strip())
    if not allowed:
        raise SnapshotError("allow_stores must be non-empty (fail-closed)")

    store_by_id = {s.id: s for s in stores}
    idem_key, parsed_stores = _validate_payload(
        payload,
        store_by_id=store_by_id,
        allowed=allowed,
        now=now or datetime.now(UTC),
        max_age_hours=max_age_hours,
        force=force,
    )

    existing = conn.execute(
        "SELECT run_id FROM ingest_receipt WHERE idempotency_key = ?",
        (idem_key,),
    ).fetchone()
    if existing is not None:
        return IngestResult(
            status="duplicate",
            run_id=int(existing["run_id"]),
            stores_ingested=0,
            listings_saved=0,
            detail=f"snapshot already ingested in run {existing['run_id']}",
        )

    try:
        cursor = conn.execute("INSERT INTO run (started_at) VALUES (?)", (now_iso(),))
    except sqlite3.IntegrityError:
        return IngestResult(
            status="busy",
            run_id=None,
            detail="another collection or ingest run is currently in progress",
        )

    run_id = int(cursor.lastrowid or 0)
    events = EventWriter(conn, run_id)
    total_saved = 0
    succeeded = False

    try:
        sync_store_table(conn, stores)
        events.run_started(len(parsed_stores))
        events.warning(f"Ingesting external snapshot for: {', '.join(s.store_id for s in parsed_stores)}")

        store_events: list[tuple[str, str, int, int, str | None]] = []
        store_warnings: list[str] = []

        # Persist all stores + ingest_receipt in a single transaction so a mid-run
        # failure never leaves store 1 committed without an idempotency receipt.
        conn.execute("BEGIN")
        try:
            for entry in parsed_stores:
                store_cfg = store_by_id[entry.store_id]
                if entry.status == "failed":
                    detail = entry.detail or "remote scrape failed"
                    record_store_run(conn, run_id, store_cfg.id, "failed", 0, entry.duration_ms, detail)
                    store_events.append((store_cfg.id, "failed", 0, entry.duration_ms, detail))
                    continue

                valid_listings = [item for item in entry.listings if _url_matches_store(item.url, store_cfg)]
                dropped = len(entry.listings) - len(valid_listings)
                if dropped:
                    store_warnings.append(
                        f"{store_cfg.id}: skipped {dropped} listing(s) with non-matching or non-http(s) link"
                    )

                saved = persist_listings(
                    conn,
                    run_id,
                    store_cfg,
                    valid_listings,
                    fx=fx,
                    captured_at=entry.captured_at,
                    manage_transaction=False,
                )
                total_saved += saved
                record_store_run(
                    conn, run_id, store_cfg.id, entry.status, saved, entry.duration_ms, entry.detail
                )
                store_events.append((store_cfg.id, entry.status, saved, entry.duration_ms, entry.detail))

            conn.execute(
                "INSERT INTO ingest_receipt (idempotency_key, run_id, ingested_at) VALUES (?, ?, ?)",
                (idem_key, run_id, now_iso()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        for msg in store_warnings:
            events.warning(msg)
        for store_id, status, count, duration_ms, ev_detail in store_events:
            events.store_started(store_id, str(store_by_id[store_id].kind))
            events.store_finished(
                store_id, status=status, count=count, duration_ms=duration_ms, detail=ev_detail
            )

        try:
            matcher.rematch(conn, aliases or {})
        except Exception as exc:  # noqa: BLE001 - grouping is derived; prices are already saved
            events.warning(f"matching games failed: {exc}")

        succeeded = True
    finally:
        # Always mark finished_at so a failure never leaves idx_run_active wedged.
        conn.execute("UPDATE run SET finished_at = ? WHERE id = ?", (now_iso(), run_id))
        if succeeded and backup_dir is not None:
            try:
                db.backup(conn, backup_dir, run_id)
            except Exception as exc:  # noqa: BLE001
                events.warning(f"database backup failed: {exc}")
        events.run_finished()

    return IngestResult(
        status="ok",
        run_id=run_id,
        stores_ingested=len(parsed_stores),
        listings_saved=total_saved,
    )
