"""Run-keyed read cache and HTTP ETag helpers for read-only JSON endpoints."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from switch_tracker.web import deps

T = TypeVar("T")

#: Public read endpoints are immutable between collection runs; allow short
#: browser/proxy reuse with background revalidation.
CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=300"
PRIVATE_CACHE_CONTROL = "private, no-cache"


#: Per-process boot nonce so restarting the server after a code deploy or local
#: edit immediately invalidates browser ETags instead of serving 304 for stale JSON.
_BOOT_ID = uuid.uuid4().hex[:8]


def data_version(conn: sqlite3.Connection) -> str:
    """Fast O(1) version token for the current database state.

    Changes whenever the server restarts, a run starts/finishes, a price point,
    listing, or game count changes (e.g. rematch), a store's enabled flag is
    toggled, or the UTC hour rolls over (affecting ``STALE_AFTER_DAYS``).
    """
    with deps.db_lock:
        row = conn.execute(
            """
            SELECT
                COALESCE((SELECT MAX(id) FROM run), 0) AS max_run_id,
                COALESCE((SELECT finished_at FROM run ORDER BY id DESC LIMIT 1), '') AS last_finished,
                COALESCE((SELECT MAX(id) FROM price_point), 0) AS max_pp_id,
                COALESCE((SELECT MAX(id) FROM listing), 0) AS max_listing_id,
                COALESCE((SELECT COUNT(*) FROM game), 0) AS game_count,
                COALESCE(
                    (SELECT GROUP_CONCAT(id, ',') FROM (SELECT id FROM store WHERE enabled = 1 ORDER BY id)),
                    ''
                ) AS enabled_stores
            """
        ).fetchone()
    hour_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H")
    raw = (
        f"{_BOOT_ID}|{row['max_run_id']}|{row['last_finished']}|{row['max_pp_id']}|"
        f"{row['max_listing_id']}|{row['game_count']}|{row['enabled_stores']}|{hour_utc}"
    )
    return hashlib.blake2b(raw.encode("utf-8"), digest_size=8).hexdigest()


def make_etag(version: str, key: str) -> str:
    """Build a weak ETag incorporating the data version and canonical request key."""
    digest = hashlib.blake2b(f"{version}|{key}".encode(), digest_size=8).hexdigest()
    return f'W/"{digest}"'


def _strip_weak(tag: str) -> str:
    stripped = tag.strip()
    if stripped.startswith("W/"):
        return stripped[2:].strip()
    return stripped


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison for ``If-None-Match``."""
    if not if_none_match:
        return False
    target = _strip_weak(etag)
    for part in if_none_match.split(","):
        candidate = part.strip()
        if candidate == "*" or _strip_weak(candidate) == target:
            return True
    return False


class ReadCache:
    """Thread-safe, bounded, run-versioned in-memory cache."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._version: str = ""
        self._entries: OrderedDict[str, Any] = OrderedDict()

    def get_or_set(self, version: str, key: str, loader: Callable[[], T]) -> T:
        with self._lock:
            if version != self._version:
                self._entries.clear()
                self._version = version
            elif key in self._entries:
                self._entries.move_to_end(key)
                cached: T = self._entries[key]
                return cached

        value = loader()

        with self._lock:
            if version == self._version:
                self._entries[key] = value
                self._entries.move_to_end(key)
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
        return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._version = ""


def cached_json(
    request: Request,
    conn: sqlite3.Connection,
    endpoint: str,
    loader: Callable[[], Any],
    *,
    private: bool = False,
) -> Response:
    """Serve a read-only JSON endpoint with weak ETag, 304, and run-keyed caching."""
    canonical_query = urlencode(sorted(request.query_params.multi_items()))
    base_key = f"{endpoint}?{canonical_query}" if canonical_query else endpoint
    key = f"private:{base_key}" if private else base_key
    version = data_version(conn)
    etag = make_etag(version, key)
    headers = {
        "ETag": etag,
        "Cache-Control": PRIVATE_CACHE_CONTROL if private else CACHE_CONTROL,
    }

    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)

    def _locked_loader() -> Any:
        with deps.db_lock:
            return loader()

    cache: ReadCache | None = getattr(request.app.state, "read_cache", None)
    payload = cache.get_or_set(version, key, _locked_loader) if cache is not None else _locked_loader()
    return JSONResponse(content=payload, headers=headers)
