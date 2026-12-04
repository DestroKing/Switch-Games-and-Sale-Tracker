"""Worker: enrich missing game box art from TitleDB and store OpenGraph tags."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sqlite3
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from switch_tracker import paths
from switch_tracker.core import db
from switch_tracker.core.matcher import match_key
from switch_tracker.events.writer import EventWriter

TITLEDB_URL = "https://raw.githubusercontent.com/blawar/titledb/master/US.en.json"
TITLEDB_TIMEOUT_S = 60.0
OG_FETCH_TIMEOUT_S = 6.0
OG_CONCURRENCY = 6
OG_MAX_BYTES = 256 * 1024
OG_MAX_REDIRECTS = 5

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: Store hosts that block plain HTTP requests with bot walls; skip them during
#: polite OpenGraph fallback fetches rather than wasting budget on 403/503s.
_BOT_WALLED_HOSTS = frozenset({"amazon.in", "flipkart.com", "play-asia.com"})

#: Trailing edition/region phrases stripped as a fallback when an exact
#: canonical title does not exist in TitleDB.
_FALLBACK_SUFFIX_PHRASES: tuple[tuple[str, ...], ...] = (
    ("code", "in", "box"),
    ("dual", "pack"),
    ("double", "pack"),
    ("triple", "pack"),
    ("limited", "oddition"),
    ("multi", "language"),
)

#: Trailing edition/region words stripped as a fallback when an exact canonical
#: title does not exist in TitleDB (e.g. "hades deluxe" -> "hades").
_FALLBACK_SUFFIX_WORDS = frozenset(
    {
        "edition",
        "deluxe",
        "definitive",
        "complete",
        "collector",
        "collectors",
        "limited",
        "special",
        "gold",
        "ultimate",
        "goty",
        "anniversary",
        "bundle",
        "steelbook",
        "divine",
        "remastered",
        "launch",
        "standard",
        "import",
        "physical",
        "japan",
        "asia",
        "eu",
        "us",
        "uk",
        "jp",
        "nsw",
        "nsw2",
        "ns",
    }
)

_ROMAN_NUMERALS: dict[str, str] = {
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "xi": "11",
    "xii": "12",
}

#: Single-letter Roman numerals only normalized after a preceding word so
#: titles like "v rally" or "x com" stay intact; exact TitleDB matches still
#: run before ``_cover_key`` (preserving e.g. "mega man x").
_CONTEXTUAL_ROMAN_NUMERALS: dict[str, str] = {
    "v": "5",
    "x": "10",
}

_UK_TO_US_SPELLING: dict[str, str] = {
    "colour": "color",
    "colours": "colors",
    "armour": "armor",
    "defence": "defense",
    "honour": "honor",
    "favour": "favor",
    "catalogue": "catalog",
    "traveller": "traveler",
    "centre": "center",
}

_MIN_PREFIX_WORDS = 2
_MIN_PREFIX_CHARS = 10

#: Sequel numbers that must never be dropped by the longest-prefix fallback
#: (e.g. "metroid prime 4 beyond" must not match "metroid prime").
_SEQUEL_TOKENS = frozenset(
    {str(n) for n in range(2, 13)} | {"ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii"}
)


@dataclass(frozen=True, slots=True)
class CoverStats:
    missing: int
    matched_titledb: int
    matched_og: int
    skipped_og: int

    @property
    def updated(self) -> int:
        return self.matched_titledb + self.matched_og


def _valid_http_url(url: object) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned
    return None


def _is_bot_walled(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return True
    return any(host == blocked or host.endswith(f".{blocked}") for blocked in _BOT_WALLED_HOSTS)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
        and ip.is_global
    )


def _is_safe_public_url(url: str) -> bool:
    """Reject non-http(s) URLs and hosts resolving to private/loopback/link-local IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        return _is_public_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not _is_public_ip(ip):
            return False
    return True


async def _fetch_og(client: httpx.AsyncClient, url: str) -> str | None:
    """Fetch an HTML store page safely (SSRF-checked redirects, HTML only, <= 256 KB)."""
    current_url = _valid_http_url(url)
    try:
        for _ in range(OG_MAX_REDIRECTS + 1):
            if current_url is None:
                return None
            if not await asyncio.to_thread(_is_safe_public_url, current_url):
                return None
            async with client.stream(
                "GET",
                current_url,
                follow_redirects=False,
                timeout=OG_FETCH_TIMEOUT_S,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        return None
                    current_url = _valid_http_url(urljoin(str(response.url), location))
                    continue
                if response.status_code >= 400:
                    return None
                content_type = response.headers.get("content-type", "").strip().lower()
                if not content_type.startswith("text/html"):
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    remaining = OG_MAX_BYTES - total
                    if remaining <= 0:
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total += remaining
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                encoding = response.encoding or "utf-8"
                html = b"".join(chunks).decode(encoding, errors="replace")
                return extract_og_image(html, str(response.url))
    except (httpx.HTTPError, OSError):
        return None
    return None


def parse_titledb_index(raw: dict[str, Any]) -> dict[str, str]:
    """Map normalized canonical title -> official Switch cover URL.

    Uses the same ``match_key`` normalizer as ``core.matcher`` so lookups align
    with ``game.canonical_title``. Prefers ``iconUrl`` over ``bannerUrl`` and
    ignores entries without a valid ``http(s)`` URL.
    """
    index: dict[str, str] = {}
    has_icon: dict[str, bool] = {}

    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        key = match_key(name)
        if not key:
            continue
        icon = _valid_http_url(entry.get("iconUrl"))
        banner = _valid_http_url(entry.get("bannerUrl"))
        url = icon or banner
        if url is None:
            continue
        if key not in index or (icon is not None and not has_icon[key]):
            index[key] = url
            has_icon[key] = icon is not None

    return index


def _read_fresh_cache(cache_path: Path, ttl_days: int) -> dict[str, str] | None:
    try:
        stat = cache_path.stat()
    except OSError:
        return None
    max_age_s = max(0, ttl_days) * 86400
    if (time.time() - stat.st_mtime) >= max_age_s:
        return None
    try:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    return {k: v for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}


def _write_json_atomic(path: Path, data: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=True, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


async def load_or_fetch_index(
    cache_path: Path,
    client: httpx.AsyncClient,
    ttl_days: int = 7,
) -> dict[str, str]:
    """Return compact ``{canonical_title: cover_url}`` index, caching on disk."""
    cached = _read_fresh_cache(cache_path, ttl_days)
    if cached is not None:
        return cached

    response = await client.get(
        TITLEDB_URL,
        headers={"Accept-Encoding": "gzip"},
        timeout=TITLEDB_TIMEOUT_S,
    )
    response.raise_for_status()
    raw = response.json()
    if not isinstance(raw, dict):
        raise ValueError("TitleDB payload is not a JSON object")

    index = parse_titledb_index(raw)
    _write_json_atomic(cache_path, index)
    return index


class _OgMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_image: str | None = None
        self.twitter_image: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        content = attr_map.get("content", "")
        if not content:
            return
        prop = attr_map.get("property", "").lower()
        name = attr_map.get("name", "").lower()
        key = prop or name
        if key in ("og:image", "og:image:secure_url") and self.og_image is None:
            self.og_image = content
        elif key in ("twitter:image", "twitter:image:src") and self.twitter_image is None:
            self.twitter_image = content


def extract_og_image(html: str, base_url: str) -> str | None:
    """Extract ``og:image`` or ``twitter:image`` from HTML, resolved against ``base_url``."""
    parser = _OgMetaParser()
    parser.feed(html)
    parser.close()
    for candidate in (parser.og_image, parser.twitter_image):
        if not candidate:
            continue
        resolved = urljoin(base_url, candidate)
        valid = _valid_http_url(resolved)
        if valid is not None:
            return valid
    return None


def _cover_key(title: str) -> str:
    """Secondary normalizer for TitleDB cover matching.

    Normalizes Roman numerals, common UK->US spelling variants, and spaced
    initialisms (``l a noire`` -> ``la noire``) without altering stored
    ``canonical_title`` values.
    """
    raw_tokens = title.lower().split()
    if not raw_tokens:
        return ""

    tokens: list[str] = []
    i = 0
    while i < len(raw_tokens):
        if len(raw_tokens[i]) == 1 and raw_tokens[i].isalpha():
            j = i + 1
            while j < len(raw_tokens) and len(raw_tokens[j]) == 1 and raw_tokens[j].isalpha():
                j += 1
            if j - i >= 2:
                tokens.append("".join(raw_tokens[i:j]))
            else:
                tokens.append(raw_tokens[i])
            i = j
        else:
            tokens.append(raw_tokens[i])
            i += 1

    normalized: list[str] = []
    for idx, token in enumerate(tokens):
        token = _UK_TO_US_SPELLING.get(token, token)
        if token in _ROMAN_NUMERALS:
            token = _ROMAN_NUMERALS[token]
        elif idx > 0 and token in _CONTEXTUAL_ROMAN_NUMERALS:
            token = _CONTEXTUAL_ROMAN_NUMERALS[token]
        normalized.append(token)
    return " ".join(normalized)


def _build_normalized_index(index: Mapping[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, url in index.items():
        norm = _cover_key(key)
        if norm:
            normalized.setdefault(norm, url)
    return normalized


def _lookup_in_index(
    canonical_title: str,
    index: Mapping[str, str],
    normalized_index: Mapping[str, str] | None = None,
) -> str | None:
    direct = index.get(canonical_title)
    if direct is not None:
        return direct

    norm_index = normalized_index if normalized_index is not None else _build_normalized_index(index)
    norm_title = _cover_key(canonical_title)
    if norm_title:
        norm_direct = norm_index.get(norm_title)
        if norm_direct is not None:
            return norm_direct

    words = canonical_title.lower().split()
    while len(words) > 1:
        stripped = False
        for phrase in _FALLBACK_SUFFIX_PHRASES:
            plen = len(phrase)
            if len(words) > plen and tuple(words[-plen:]) == phrase:
                del words[-plen:]
                stripped = True
                break
        if not stripped and words[-1] in _FALLBACK_SUFFIX_WORDS:
            words.pop()
            stripped = True
        if not stripped:
            break
        candidate_raw = " ".join(words)
        candidate = index.get(candidate_raw)
        if candidate is not None:
            return candidate
        candidate_norm = _cover_key(candidate_raw)
        if candidate_norm:
            candidate = norm_index.get(candidate_norm)
            if candidate is not None:
                return candidate

    norm_words = norm_title.split()
    for end in range(len(norm_words) - 1, _MIN_PREFIX_WORDS - 1, -1):
        if any(token in _SEQUEL_TOKENS for token in norm_words[end:]):
            break
        prefix = " ".join(norm_words[:end])
        if len(prefix) < _MIN_PREFIX_CHARS:
            break
        candidate = norm_index.get(prefix)
        if candidate is not None:
            return candidate

    return None


def _missing_games(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        """
        SELECT DISTINCT g.canonical_title, g.platform
        FROM game g
        WHERE NOT EXISTS (
            SELECT 1
            FROM game gc
            WHERE gc.canonical_title = g.canonical_title
              AND gc.platform = g.platform
              AND gc.cover_url IS NOT NULL
              AND TRIM(gc.cover_url) != ''
        )
        AND NOT EXISTS (
            SELECT 1
            FROM listing l
            JOIN game gl ON gl.id = l.game_id
            WHERE gl.canonical_title = g.canonical_title
              AND gl.platform = g.platform
              AND l.image_url IS NOT NULL
              AND (l.image_url LIKE 'https://%' OR l.image_url LIKE 'http://%')
        )
        ORDER BY g.canonical_title, g.platform
        """
    ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _pick_og_url(conn: sqlite3.Connection, canonical_title: str, platform: str) -> str | None:
    rows = conn.execute(
        """
        SELECT l.url
        FROM listing l
        JOIN game g ON g.id = l.game_id
        WHERE g.canonical_title = ? AND g.platform = ?
        ORDER BY (l.condition = 'NEW') DESC, l.id ASC
        """,
        (canonical_title, platform),
    ).fetchall()
    for row in rows:
        url = _valid_http_url(row[0])
        if url is not None and not _is_bot_walled(url):
            return url
    return None


async def enrich_missing_covers(
    conn: sqlite3.Connection,
    index: Mapping[str, str],
    *,
    og_fetcher: Callable[[str], Awaitable[str | None]] | None = None,
    max_og_fetches: int = 150,
) -> CoverStats:
    """Fill ``game.cover_url`` for matched games that currently have no cover."""
    missing = _missing_games(conn)
    if not missing:
        return CoverStats(missing=0, matched_titledb=0, matched_og=0, skipped_og=0)

    normalized_index = _build_normalized_index(index)
    updates: dict[tuple[str, str], str] = {}
    remaining: list[tuple[str, str]] = []

    for key in missing:
        canonical_title, platform = key
        # TitleDB only indexes Switch 1 eShop titles; never match Switch 2 games
        # against Switch 1 box art (let them fall through to store OG fallback).
        url = (
            _valid_http_url(_lookup_in_index(canonical_title, index, normalized_index))
            if platform != "SWITCH2"
            else None
        )
        if url is not None:
            updates[key] = url
        else:
            remaining.append(key)

    matched_titledb = len(updates)
    matched_og = 0
    skipped_og = 0

    if og_fetcher is not None and remaining and max_og_fetches > 0:
        targets: list[tuple[tuple[str, str], str]] = []
        for key in remaining:
            candidate_url = _pick_og_url(conn, key[0], key[1])
            if candidate_url is None:
                skipped_og += 1
                continue
            if len(targets) < max_og_fetches:
                targets.append((key, candidate_url))
            else:
                skipped_og += 1

        if targets:
            sem = asyncio.Semaphore(OG_CONCURRENCY)

            async def _fetch_one(key: tuple[str, str], url: str) -> tuple[tuple[str, str], str | None]:
                async with sem:
                    try:
                        found = await asyncio.wait_for(og_fetcher(url), timeout=OG_FETCH_TIMEOUT_S)
                    except (TimeoutError, Exception):  # noqa: BLE001 - one bad page must not fail the batch
                        return key, None
                    return key, _valid_http_url(found)

            results = await asyncio.gather(*(_fetch_one(k, u) for k, u in targets))
            for key, found_url in results:
                if found_url is not None:
                    updates[key] = found_url
                    matched_og += 1

    if updates:
        started_tx = conn.isolation_level is None and not conn.in_transaction
        if started_tx:
            conn.execute("BEGIN")
        try:
            conn.executemany(
                "UPDATE game SET cover_url = ? WHERE canonical_title = ? AND platform = ? "
                "AND (cover_url IS NULL OR TRIM(cover_url) = '')",
                [(url, title, platform) for (title, platform), url in updates.items()],
            )
            if started_tx:
                conn.execute("COMMIT")
            else:
                conn.commit()
        except Exception:
            if started_tx:
                conn.execute("ROLLBACK")
            raise

    return CoverStats(
        missing=len(missing),
        matched_titledb=matched_titledb,
        matched_og=matched_og,
        skipped_og=skipped_og,
    )


async def run(run_id: int) -> int:
    conn = db.connect()
    db.ensure_schema(conn)
    events = EventWriter(conn, run_id)
    events.run_started(0)

    try:
        cache_path = paths.data_dir() / "titledb_covers.json"
        async with httpx.AsyncClient(
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            index: dict[str, str] = {}
            try:
                index = await load_or_fetch_index(cache_path, client)
                events.warning(f"Loaded {len(index)} official Switch covers from TitleDB.")
            except (httpx.HTTPError, OSError, ValueError) as exc:
                events.warning(f"Could not load TitleDB cover index ({exc}); falling back to store pages.")

            async def _fetch_og_for_client(url: str) -> str | None:
                return await _fetch_og(client, url)

            stats = await enrich_missing_covers(conn, index, og_fetcher=_fetch_og_for_client)
            if stats.missing == 0:
                events.warning("Every matched game already has a cover image.")
            else:
                events.warning(
                    f"Covers updated: {stats.updated}/{stats.missing} missing games "
                    f"({stats.matched_titledb} from TitleDB, {stats.matched_og} from store pages)."
                )
    except Exception as exc:  # noqa: BLE001 - worker must never leave run unfinished
        events.warning(f"Cover fetch stopped early: {exc}")
    finally:
        conn.execute("UPDATE run SET finished_at = ? WHERE id = ?", (db.now_iso(), run_id))
        events.run_finished()
        conn.close()
    return 0
