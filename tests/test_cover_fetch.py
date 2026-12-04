"""Cover fetcher service: TitleDB index, OpenGraph fallback, and DB enrichment."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

import httpx

from switch_tracker.core import db, matcher
from switch_tracker.services import cover_fetch


def _setup_db(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "covers.db")
    db.ensure_schema(conn)
    conn.execute(
        "INSERT INTO store VALUES ('nistore','NI Store','https://nistore.in','WOOCOMMERCE','INR',2,1)"
    )
    conn.execute("INSERT INTO store VALUES ('amazon','Amazon','https://www.amazon.in','BROWSER','INR',1,1)")
    return conn


def _add_listing(
    conn: sqlite3.Connection,
    listing_id: int,
    store: str,
    title: str,
    url: str,
    *,
    platform: str = "SWITCH",
    region: str = "IN",
    image_url: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO listing (id, store_id, sku, url, raw_title, platform, region, condition, "
        "image_url, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,'NEW',?,'t','t')",
        (listing_id, store, f"sku{listing_id}", url, title, platform, region, image_url),
    )


class TestParseTitledbIndex:
    def test_normalizes_titles_prefers_icon_over_banner_and_filters_invalid_urls(self) -> None:
        raw = {
            "0100F2C0115B6000": {
                "name": "The Legend of Zelda™: Tears of the Kingdom",
                "iconUrl": "https://img.example/totk-icon.jpg",
                "bannerUrl": "https://img.example/totk-banner.jpg",
            },
            "0100152000022000": {
                "name": "Mario Kart 8 Deluxe",
                "iconUrl": "",
                "bannerUrl": "https://img.example/mk8-banner.jpg",
            },
            "0100BAD": {
                "name": "Bad Scheme Game",
                "iconUrl": "javascript:alert(1)",
                "bannerUrl": "ftp://invalid.example/a.jpg",
            },
            "0100DUP_BANNER_FIRST": {
                "name": "Hollow Knight",
                "bannerUrl": "https://img.example/hk-banner.jpg",
            },
            "0100DUP_ICON_SECOND": {
                "name": "Hollow Knight",
                "iconUrl": "https://img.example/hk-icon.jpg",
            },
            "not_a_dict": "ignored",
        }

        index = cover_fetch.parse_titledb_index(raw)
        assert index[matcher.match_key("The Legend of Zelda: Tears of the Kingdom")] == (
            "https://img.example/totk-icon.jpg"
        )
        assert index[matcher.match_key("Mario Kart 8 Deluxe")] == "https://img.example/mk8-banner.jpg"
        assert index[matcher.match_key("Hollow Knight")] == "https://img.example/hk-icon.jpg"
        assert matcher.match_key("Bad Scheme Game") not in index


class TestLoadOrFetchIndex:
    def test_reads_fresh_cache_without_network(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "titledb_covers.json"
        cache_path.write_text(json.dumps({"hades": "https://img.example/hades.jpg"}), encoding="utf-8")

        def fail_transport(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("network should not be called when cache is fresh")

        async def _run() -> dict[str, str]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fail_transport)) as client:
                return await cover_fetch.load_or_fetch_index(cache_path, client, ttl_days=7)

        assert asyncio.run(_run()) == {"hades": "https://img.example/hades.jpg"}

    def test_fetches_and_caches_when_missing_or_stale(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "titledb_covers.json"
        cache_path.write_text(json.dumps({"old": "https://img.example/old.jpg"}), encoding="utf-8")
        old_mtime = time.time() - 10 * 86400
        os.utime(cache_path, (old_mtime, old_mtime))

        calls = 0

        def ok_transport(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert request.headers.get("accept-encoding") == "gzip"
            return httpx.Response(
                200,
                json={"1": {"name": "Celeste", "iconUrl": "https://img.example/celeste.jpg"}},
            )

        async def _run() -> dict[str, str]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(ok_transport)) as client:
                return await cover_fetch.load_or_fetch_index(cache_path, client, ttl_days=7)

        result = asyncio.run(_run())
        assert calls == 1
        assert result == {"celeste": "https://img.example/celeste.jpg"}
        assert json.loads(cache_path.read_text(encoding="utf-8")) == result


class TestExtractOgImage:
    def test_extracts_og_image_and_resolves_relative_url(self) -> None:
        html = """
        <html><head>
          <meta content="/assets/boxart.jpg" property="og:image" />
          <meta name="twitter:image" content="https://cdn.example/tw.jpg" />
        </head></html>
        """
        assert (
            cover_fetch.extract_og_image(html, "https://nistore.in/product/hades")
            == "https://nistore.in/assets/boxart.jpg"
        )

    def test_falls_back_to_twitter_image_and_rejects_non_http(self) -> None:
        html = """
        <html><head>
          <meta property="og:image" content="javascript:alert(1)" />
          <meta name="twitter:image" content="https://cdn.example/tw.jpg" />
        </head></html>
        """
        assert cover_fetch.extract_og_image(html, "https://nistore.in/") == "https://cdn.example/tw.jpg"
        assert cover_fetch.extract_og_image("<html><head></head></html>", "https://nistore.in/") is None


class TestEnrichMissingCovers:
    def test_matches_titledb_preserves_existing_falls_back_to_og_and_is_idempotent(
        self, tmp_path: Path
    ) -> None:
        conn = _setup_db(tmp_path)
        # 1. Exact TitleDB match across two regions
        _add_listing(conn, 1, "nistore", "Hades", "https://nistore.in/hades")
        _add_listing(conn, 2, "amazon", "Hades (Asia)", "https://www.amazon.in/dp/1", region="ASIA_EN")
        # 2. Fallback edition-suffix match ("celeste deluxe" -> "celeste")
        _add_listing(conn, 3, "nistore", "Celeste Deluxe Edition", "https://nistore.in/celeste")
        # 3. Already has listing image_url -> must be skipped
        _add_listing(
            conn,
            4,
            "nistore",
            "Pikmin 4",
            "https://nistore.in/pikmin4",
            image_url="https://cdn.example/pikmin4.jpg",
        )
        # 4. Miss in TitleDB, non-bot-walled store -> OG fallback
        _add_listing(conn, 5, "nistore", "Indie Gem", "https://nistore.in/indie-gem")
        # 5. Miss in TitleDB, bot-walled store only -> skipped by OG fallback
        _add_listing(conn, 6, "amazon", "Blocked Only", "https://www.amazon.in/dp/B00000")
        # 6. Pre-existing game.cover_url -> must be preserved
        _add_listing(conn, 7, "nistore", "Already Covered", "https://nistore.in/covered")
        matcher.rematch(conn)
        conn.execute(
            "UPDATE game SET cover_url = 'https://existing.example/keep.jpg' WHERE canonical_title = ?",
            (matcher.match_key("Already Covered"),),
        )

        index = {
            matcher.match_key("Hades"): "https://titledb.example/hades.jpg",
            matcher.match_key("Celeste"): "https://titledb.example/celeste.jpg",
            matcher.match_key("Already Covered"): "https://titledb.example/should-not-overwrite.jpg",
        }
        fetched_urls: list[str] = []

        async def fake_og(url: str) -> str | None:
            fetched_urls.append(url)
            if url == "https://nistore.in/indie-gem":
                return "https://nistore.in/og/indie-gem.jpg"
            return None

        stats = asyncio.run(cover_fetch.enrich_missing_covers(conn, index, og_fetcher=fake_og))
        assert stats.missing == 4  # Hades, Celeste Deluxe, Indie Gem, Blocked Only
        assert stats.matched_titledb == 2
        assert stats.matched_og == 1
        assert stats.skipped_og == 1
        assert stats.updated == 3
        assert fetched_urls == ["https://nistore.in/indie-gem"]

        covers = {
            (r["canonical_title"], r["region"]): r["cover_url"]
            for r in conn.execute("SELECT canonical_title, region, cover_url FROM game")
        }
        assert covers[(matcher.match_key("Hades"), "IN")] == "https://titledb.example/hades.jpg"
        assert covers[(matcher.match_key("Hades"), "ASIA_EN")] == "https://titledb.example/hades.jpg"
        assert (
            covers[(matcher.match_key("Celeste Deluxe Edition"), "IN")]
            == "https://titledb.example/celeste.jpg"
        )
        assert covers[(matcher.match_key("Indie Gem"), "IN")] == "https://nistore.in/og/indie-gem.jpg"
        assert covers[(matcher.match_key("Blocked Only"), "IN")] is None
        assert covers[(matcher.match_key("Pikmin 4"), "IN")] is None
        assert covers[(matcher.match_key("Already Covered"), "IN")] == "https://existing.example/keep.jpg"

        # Idempotent re-run: only "Blocked Only" remains missing; nothing new updated.
        fetched_urls.clear()
        second = asyncio.run(cover_fetch.enrich_missing_covers(conn, index, og_fetcher=fake_og))
        assert second.missing == 1
        assert second.updated == 0
        assert fetched_urls == []
        conn.close()


class TestSmartCoverLookup:
    def test_roman_numerals_uk_spelling_initialisms_and_exact_priority(self) -> None:
        index = {
            "no more heroes 3": "https://titledb.example/nmh3.jpg",
            "ultra street fighter ii": "https://titledb.example/usf2.jpg",
            "shin megami tensei 5": "https://titledb.example/smt5.jpg",
            "mega man x": "https://titledb.example/mmx.jpg",
            "mega man 10": "https://titledb.example/mm10.jpg",
            "sonic colors ultimate": "https://titledb.example/sonic.jpg",
            "la noire": "https://titledb.example/lanoire.jpg",
        }
        assert cover_fetch._lookup_in_index("no more heroes iii", index) == "https://titledb.example/nmh3.jpg"
        assert (
            cover_fetch._lookup_in_index("ultra street fighter 2", index)
            == "https://titledb.example/usf2.jpg"
        )
        assert (
            cover_fetch._lookup_in_index("shin megami tensei v", index) == "https://titledb.example/smt5.jpg"
        )
        # Exact match wins over normalized Roman numeral ("x" -> "10").
        assert cover_fetch._lookup_in_index("mega man x", index) == "https://titledb.example/mmx.jpg"
        assert (
            cover_fetch._lookup_in_index("sonic colours ultimate", index)
            == "https://titledb.example/sonic.jpg"
        )
        assert cover_fetch._lookup_in_index("l a noire", index) == "https://titledb.example/lanoire.jpg"

    def test_suffix_stripping_and_safe_longest_prefix_matching(self) -> None:
        index = {
            "adventure time pirates enchiridion": "https://titledb.example/at.jpg",
            "fire emblem engage": "https://titledb.example/fee.jpg",
            "oddworld soulstorm": "https://titledb.example/oddworld.jpg",
            "hades": "https://titledb.example/hades.jpg",
            "short ab": "https://titledb.example/short.jpg",
        }
        assert (
            cover_fetch._lookup_in_index("adventure time pirates enchiridion code in box", index)
            == "https://titledb.example/at.jpg"
        )
        assert (
            cover_fetch._lookup_in_index("fire emblem engage divine", index)
            == "https://titledb.example/fee.jpg"
        )
        assert (
            cover_fetch._lookup_in_index("oddworld soulstorm limited oddition", index)
            == "https://titledb.example/oddworld.jpg"
        )
        # Pure longest-word-prefix fallback for unknown trailing words (>= 2 words, >= 10 chars).
        assert (
            cover_fetch._lookup_in_index("fire emblem engage mystery steelcase", index)
            == "https://titledb.example/fee.jpg"
        )
        # Short or single-word prefixes must not falsely match.
        assert cover_fetch._lookup_in_index("hades mystery spin off", index) is None
        assert cover_fetch._lookup_in_index("short ab extra", index) is None

    def test_prefix_fallback_does_not_strip_sequel_tokens(self) -> None:
        index = {
            "metroid prime": "https://titledb.example/mp1.jpg",
            "xenoblade chronicles": "https://titledb.example/xc1.jpg",
        }
        assert cover_fetch._lookup_in_index("metroid prime 4 beyond", index) is None
        assert cover_fetch._lookup_in_index("metroid prime iv beyond", index) is None
        assert cover_fetch._lookup_in_index("xenoblade chronicles 3 special", index) is None

    def test_switch2_games_skip_titledb_and_use_og_fallback(self, tmp_path: Path) -> None:
        conn = _setup_db(tmp_path)
        _add_listing(
            conn,
            1,
            "nistore",
            "Metroid Prime 4",
            "https://nistore.in/mp4-sw2",
            platform="SWITCH2",
        )
        matcher.rematch(conn)

        index = {matcher.match_key("Metroid Prime 4"): "https://titledb.example/switch1-cover.jpg"}
        og_calls: list[str] = []

        async def fake_og(url: str) -> str | None:
            og_calls.append(url)
            return "https://nistore.in/og/mp4-sw2.jpg"

        stats = asyncio.run(cover_fetch.enrich_missing_covers(conn, index, og_fetcher=fake_og))
        assert stats.matched_titledb == 0
        assert stats.matched_og == 1
        assert og_calls == ["https://nistore.in/mp4-sw2"]
        row = conn.execute("SELECT cover_url FROM game WHERE platform = 'SWITCH2'").fetchone()
        assert row["cover_url"] == "https://nistore.in/og/mp4-sw2.jpg"
        conn.close()

    def test_default_max_og_fetches_is_150(self) -> None:
        import inspect

        sig = inspect.signature(cover_fetch.enrich_missing_covers)
        assert sig.parameters["max_og_fetches"].default == 150


class TestSchemaMigration:
    def test_ensure_schema_adds_cover_url_to_legacy_game_table(self, tmp_path: Path) -> None:
        conn = db.connect(tmp_path / "legacy.db")
        conn.executescript(
            """
            CREATE TABLE game (
              id              INTEGER PRIMARY KEY AUTOINCREMENT,
              canonical_title TEXT NOT NULL,
              platform        TEXT NOT NULL,
              region          TEXT NOT NULL,
              UNIQUE (canonical_title, platform, region)
            );
            INSERT INTO game (canonical_title, platform, region) VALUES ('hades', 'SWITCH', 'IN');
            """
        )

        db.ensure_schema(conn)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(game)")}
        assert "cover_url" in cols

        # Idempotent on repeat calls and preserves existing rows.
        db.ensure_schema(conn)
        row = conn.execute("SELECT canonical_title, cover_url FROM game").fetchone()
        assert (row["canonical_title"], row["cover_url"]) == ("hades", None)
        conn.close()


class TestOgFetchHardening:
    def test_is_safe_public_url_rejects_private_loopback_and_link_local(self) -> None:
        assert cover_fetch._is_safe_public_url("http://127.0.0.1/admin") is False
        assert cover_fetch._is_safe_public_url("http://169.254.169.254/latest/meta-data/") is False
        assert cover_fetch._is_safe_public_url("http://10.0.0.1/internal") is False
        assert cover_fetch._is_safe_public_url("http://[::1]/local") is False
        assert cover_fetch._is_safe_public_url("file:///etc/passwd") is False
        assert cover_fetch._is_safe_public_url("https://93.184.216.34/game") is True

    def test_fetch_og_ignores_non_html_and_unsafe_redirects(self) -> None:
        def transport(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/binary":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/octet-stream"},
                    content=b'<meta property="og:image" content="https://cdn.example/a.jpg">',
                )
            if request.url.path == "/redirect-loopback":
                return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
            if request.url.path == "/ok":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    text='<html><head><meta property="og:image" content="https://cdn.example/ok.jpg"></head></html>',
                )
            return httpx.Response(404)

        async def _run() -> tuple[str | None, str | None, str | None]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
                non_html = await cover_fetch._fetch_og(client, "https://93.184.216.34/binary")
                bad_redir = await cover_fetch._fetch_og(client, "https://93.184.216.34/redirect-loopback")
                good = await cover_fetch._fetch_og(client, "https://93.184.216.34/ok")
                return non_html, bad_redir, good

        assert asyncio.run(_run()) == (None, None, "https://cdn.example/ok.jpg")


class TestTitleDbMetadata:
    def test_parse_release_date_formats_yyyymmdd_and_rejects_invalid_values(self) -> None:
        assert cover_fetch.parse_release_date(20230512) == "2023-05-12"
        assert cover_fetch.parse_release_date("20170303") == "2017-03-03"
        assert cover_fetch.parse_release_date("2020-09-17") == "2020-09-17"
        assert cover_fetch.parse_release_date(None) is None
        assert cover_fetch.parse_release_date(True) is None
        assert cover_fetch.parse_release_date(0) is None
        assert cover_fetch.parse_release_date(20230230) is None
        assert cover_fetch.parse_release_date("not-a-date") is None

    def test_parse_titledb_metadata_extracts_cover_release_date_and_publisher(self) -> None:
        raw = {
            "01001": {
                "name": "Hollow Knight",
                "bannerUrl": "https://img.example/hk-banner.jpg",
                "releaseDate": 20190612,
                "publisher": "Team Cherry",
            },
            "01002": {
                "name": "Hollow Knight",
                "iconUrl": "https://img.example/hk-icon.jpg",
                "releaseDate": 20180612,
                "publisher": "Other Publisher",
            },
            "01003": {
                "name": "Metadata Only Game",
                "releaseDate": "20210501",
                "publisher": "  Indie Pub  ",
            },
            "01004": {
                "name": "Empty Entry",
                "iconUrl": "ftp://bad.example/x.jpg",
                "releaseDate": 99999999,
                "publisher": "   ",
            },
        }
        meta = cover_fetch.parse_titledb_metadata(raw)
        assert meta[matcher.match_key("Hollow Knight")] == {
            "cover_url": "https://img.example/hk-icon.jpg",
            "release_date": "2018-06-12",
            "publisher": "Team Cherry",
        }
        assert meta[matcher.match_key("Metadata Only Game")] == {
            "release_date": "2021-05-01",
            "publisher": "Indie Pub",
        }
        assert matcher.match_key("Empty Entry") not in meta

    def test_metadata_cache_handles_legacy_str_and_rich_dict_formats(self, tmp_path: Path) -> None:
        cache_path = tmp_path / "titledb_covers.json"
        # Mixed legacy str entry + rich dict entry on disk.
        cache_path.write_text(
            json.dumps(
                {
                    "hades": "https://img.example/hades.jpg",
                    "celeste": {
                        "cover_url": "https://img.example/celeste.jpg",
                        "release_date": "2018-01-25",
                        "publisher": "Matt Makes Games",
                    },
                }
            ),
            encoding="utf-8",
        )

        def fail_transport(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("network should not be called when cache is fresh")

        async def _run() -> tuple[dict[str, cover_fetch.TitleDbEntry], dict[str, str]]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(fail_transport)) as client:
                rich = await cover_fetch.load_or_fetch_metadata_index(cache_path, client, ttl_days=7)
                legacy = await cover_fetch.load_or_fetch_index(cache_path, client, ttl_days=7)
                return rich, legacy

        rich, legacy = asyncio.run(_run())
        assert rich == {
            "hades": {"cover_url": "https://img.example/hades.jpg"},
            "celeste": {
                "cover_url": "https://img.example/celeste.jpg",
                "release_date": "2018-01-25",
                "publisher": "Matt Makes Games",
            },
        }
        assert legacy == {
            "hades": "https://img.example/hades.jpg",
            "celeste": "https://img.example/celeste.jpg",
        }

    def test_backfill_titledb_metadata_populates_covered_games_skips_switch2_and_is_idempotent(
        self, tmp_path: Path
    ) -> None:
        conn = _setup_db(tmp_path)
        # 1. Switch 1 game that already has listing image_url -> still gets metadata backfilled.
        _add_listing(
            conn,
            1,
            "nistore",
            "Hades",
            "https://nistore.in/hades",
            image_url="https://cdn.example/hades.jpg",
        )
        _add_listing(conn, 2, "amazon", "Hades (Asia)", "https://www.amazon.in/dp/1", region="ASIA_EN")
        # 2. Switch 1 game with existing release_date -> preserves release_date, fills publisher only.
        _add_listing(conn, 3, "nistore", "Celeste Deluxe Edition", "https://nistore.in/celeste")
        # 3. Switch 2 game with same title -> must be skipped by TitleDB backfill.
        _add_listing(
            conn,
            4,
            "nistore",
            "Hades",
            "https://nistore.in/hades-sw2",
            platform="SWITCH2",
        )
        matcher.rematch(conn)
        conn.execute(
            "UPDATE game SET cover_url = 'https://existing.example/celeste.jpg', "
            "release_date = '2018-01-01' WHERE canonical_title = ?",
            (matcher.match_key("Celeste Deluxe Edition"),),
        )

        # Legacy str-only index must be a safe no-op.
        assert cover_fetch.backfill_titledb_metadata(conn, {"hades": "https://img.example/hades.jpg"}) == 0

        rich_index: dict[str, cover_fetch.TitleDbEntry] = {
            matcher.match_key("Hades"): {
                "cover_url": "https://titledb.example/hades.jpg",
                "release_date": "2020-09-17",
                "publisher": "Supergiant Games",
            },
            matcher.match_key("Celeste"): {
                "cover_url": "https://titledb.example/celeste.jpg",
                "release_date": "2018-01-25",
                "publisher": "Matt Makes Games",
            },
        }
        updated = cover_fetch.backfill_titledb_metadata(conn, rich_index)
        assert updated == 2

        rows = {
            (r["canonical_title"], r["platform"], r["region"]): (r["release_date"], r["publisher"])
            for r in conn.execute(
                "SELECT canonical_title, platform, region, release_date, publisher FROM game"
            )
        }
        assert rows[(matcher.match_key("Hades"), "SWITCH", "IN")] == ("2020-09-17", "Supergiant Games")
        assert rows[(matcher.match_key("Hades"), "SWITCH", "ASIA_EN")] == ("2020-09-17", "Supergiant Games")
        assert rows[(matcher.match_key("Celeste Deluxe Edition"), "SWITCH", "IN")] == (
            "2018-01-01",
            "Matt Makes Games",
        )
        assert rows[(matcher.match_key("Hades"), "SWITCH2", "IN")] == (None, None)

        # Idempotent on repeat run.
        assert cover_fetch.backfill_titledb_metadata(conn, rich_index) == 0
        conn.close()
