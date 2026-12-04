"""Tests for Rarity Radar query logic, HTTP endpoints, and CloudGuard access."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switch_tracker import paths
from switch_tracker.core import db
from switch_tracker.web import deps, rarity
from switch_tracker.web.app import create_app
from switch_tracker.web.guard import PUBLIC_GET
from switch_tracker.web.runs import PidLock, RunLauncher

PAGE_HOST = "127.0.0.1:4173"
PAGE_ORIGIN = f"http://{PAGE_HOST}"
CLOUD_HOST = "prices.example.org"
CLOUD_ORIGIN = f"https://{CLOUD_HOST}"
ADMIN_TOKEN = "0123456789abcdefghijklmnopqrstuvwxyzABCD"


def _iso(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_stores(conn: sqlite3.Connection) -> None:
    stores = [
        ("gameloot", "GameLoot", "https://gameloot.in", "WOOCOMMERCE", "INR", 2, 1),
        ("nistore", "NI Gaming Store", "https://nistore.in", "WOOCOMMERCE", "INR", 2, 1),
        ("nekavo", "NEKAVO", "https://nekavo.com", "WOOCOMMERCE", "INR", 2, 1),
        ("amazon_in", "Amazon India", "https://amazon.in", "BROWSER", "INR", 1, 1),
        ("playasia", "Play-Asia", "https://play-asia.com", "PLAYASIA", "USD", 3, 1),
    ]
    conn.executemany("INSERT INTO store VALUES (?, ?, ?, ?, ?, ?, ?)", stores)


def _add_run(conn: sqlite3.Connection, run_id: int, days_ago: int, ok_stores: list[str]) -> str:
    ts = _iso(days_ago)
    conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (?, ?, ?)", (run_id, ts, ts))
    for store_id in ok_stores:
        conn.execute(
            "INSERT INTO run_store (run_id, store_id, status, listings_found, duration_ms) "
            "VALUES (?, ?, 'ok', 10, 100)",
            (run_id, store_id),
        )
    return ts


def _add_game(
    conn: sqlite3.Connection,
    canonical_title: str,
    platform: str = "SWITCH",
    region: str = "USA",
    *,
    release_date: str | None = None,
    publisher: str | None = None,
    cover_url: str | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO game (canonical_title, platform, region, cover_url, release_date, publisher) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (canonical_title, platform, region, cover_url, release_date, publisher),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _add_listing(
    conn: sqlite3.Connection,
    store_id: str,
    sku: str,
    game_id: int,
    raw_title: str,
    *,
    platform: str = "SWITCH",
    region: str = "USA",
    condition: str = "NEW",
    image_url: str | None = None,
    ts: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO listing "
        "(store_id, sku, game_id, url, raw_title, platform, region, "
        "condition, image_url, first_seen, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            store_id,
            sku,
            game_id,
            f"https://{store_id}.example/{sku}",
            raw_title,
            platform,
            region,
            condition,
            image_url,
            ts,
            ts,
        ),
    )
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _add_pp(
    conn: sqlite3.Connection,
    listing_id: int,
    run_id: int,
    ts: str,
    inr_price: float | None,
    in_stock: int,
) -> None:
    conn.execute(
        "INSERT INTO price_point "
        "(listing_id, run_id, captured_at, native_currency, native_price, inr_price, in_stock) "
        "VALUES (?, ?, ?, 'INR', ?, ?, ?)",
        (listing_id, run_id, ts, inr_price or 0.0, inr_price, in_stock),
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "rarity.db")
    db.ensure_schema(connection)
    _seed_stores(connection)
    yield connection
    connection.close()


class TestRarityTiersAndGuards:
    def test_all_six_tabs_and_evergreen_exclusion(self, conn: sqlite3.Connection) -> None:
        all_stores = ["gameloot", "nistore", "nekavo", "amazon_in", "playasia"]
        ts1 = _add_run(conn, 1, days_ago=14, ok_stores=all_stores)
        ts2 = _add_run(conn, 2, days_ago=0, ok_stores=all_stores)

        # 1. Pre-Owned Only (Switch 1): 0 NEW, 1 PRE_OWNED, 1 OOS -> pre_owned + buy_soon + oop
        g_po = _add_game(
            conn,
            "astral chain",
            release_date="2019-08-30",
            publisher="Nintendo",
            cover_url="https://cdn.example/astral.jpg",
        )
        l_po_used = _add_listing(
            conn, "gameloot", "ac-used", g_po, "Astral Chain (Pre-Owned)", condition="PRE_OWNED", ts=ts1
        )
        l_po_oos = _add_listing(conn, "nistore", "ac-new", g_po, "Astral Chain", condition="NEW", ts=ts1)
        _add_pp(conn, l_po_used, 1, ts1, 3200.0, 1)
        _add_pp(conn, l_po_used, 2, ts2, 3499.0, 1)
        _add_pp(conn, l_po_oos, 1, ts1, 4200.0, 0)
        _add_pp(conn, l_po_oos, 2, ts2, 4200.0, 0)

        # 2. Vanishing via OOS pressure + OOP (Switch 1): 1 NEW, 1 OOS
        g_van = _add_game(conn, "xenoblade 2", release_date="2017-12-01", publisher="Nintendo")
        l_van1 = _add_listing(conn, "gameloot", "xb2-1", g_van, "Xenoblade Chronicles 2", ts=ts1)
        l_van2 = _add_listing(conn, "nistore", "xb2-2", g_van, "Xenoblade Chronicles 2", ts=ts1)
        _add_pp(conn, l_van1, 1, ts1, 4000.0, 1)
        _add_pp(conn, l_van1, 2, ts2, 4500.0, 1)
        _add_pp(conn, l_van2, 1, ts1, 4100.0, 1)
        _add_pp(conn, l_van2, 2, ts2, 4100.0, 0)

        # 3. Evergreen Nintendo reprint (8y old, 3 India NEW stores) -> MUST NOT be flagged!
        g_ever = _add_game(conn, "mario kart 8 deluxe", release_date="2017-04-28", publisher="Nintendo")
        for idx, sid in enumerate(["gameloot", "nistore", "nekavo"]):
            lid = _add_listing(conn, sid, f"mk8-{idx}", g_ever, "Mario Kart 8 Deluxe", ts=ts1)
            _add_pp(conn, lid, 1, ts1, 4199.0, 1)
            _add_pp(conn, lid, 2, ts2, 4199.0, 1)

        # 4. Uncorroborated shovelware (1 India NEW store, no corroborator) -> NOT flagged
        g_shov = _add_game(conn, "cheap shovelware")
        l_shov = _add_listing(conn, "gameloot", "shov-1", g_shov, "Cheap Shovelware", ts=ts1)
        _add_pp(conn, l_shov, 1, ts1, 999.0, 1)
        _add_pp(conn, l_shov, 2, ts2, 999.0, 1)

        # 5. Restocked (was 1 store in run 1, now 3 stores in run 2) -> restocked tab
        g_rest = _add_game(conn, "metroid dread", release_date="2021-10-08", publisher="Nintendo")
        for idx, sid in enumerate(["gameloot", "nistore", "nekavo"]):
            lid = _add_listing(conn, sid, f"md-{idx}", g_rest, "Metroid Dread", ts=ts1)
            _add_pp(conn, lid, 1, ts1, 4299.0, 1 if idx == 0 else 0)
            _add_pp(conn, lid, 2, ts2, 4299.0, 1)

        # 6. Recently Gone (was in stock in run 1, 0 India now, Play-Asia fallback) -> gone tab
        g_gone = _add_game(conn, "bayonetta 2", release_date="2018-02-16", publisher="Nintendo")
        l_gone_in = _add_listing(conn, "gameloot", "b2-in", g_gone, "Bayonetta 2", ts=ts1)
        l_gone_pa = _add_listing(conn, "playasia", "b2-pa", g_gone, "Bayonetta 2", ts=ts1)
        _add_pp(conn, l_gone_in, 1, ts1, 3999.0, 1)
        _add_pp(conn, l_gone_in, 2, ts2, 3999.0, 0)
        _add_pp(conn, l_gone_pa, 2, ts2, 4000.0, 1)

        # 7. Switch 2 Low Supply (even PRE_OWNED + old date -> NEVER pre_owned_only or oop!)
        g_sw2 = _add_game(
            conn,
            "mario kart world",
            platform="SWITCH2",
            release_date="2020-01-01",
            publisher="Nintendo",
        )
        l_sw2 = _add_listing(
            conn,
            "gameloot",
            "mkw-1",
            g_sw2,
            "Mario Kart World Switch 2",
            platform="SWITCH2",
            condition="PRE_OWNED",
            ts=ts1,
        )
        _add_pp(conn, l_sw2, 2, ts2, 5499.0, 1)
        conn.commit()

        buy_soon = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon"))
        assert buy_soon["history_days"] == 14
        assert buy_soon["counts"] == {
            "buy_soon": 1,  # xenoblade 2 (NEW + active OOS/depletion; pre_owned & SW2 have their own tabs)
            "pre_owned": 1,  # astral chain only (never SW2)
            "oop": 2,  # astral chain, xenoblade 2 (never evergreen mk8, never SW2)
            "restocked": 1,  # metroid dread
            "gone": 1,  # bayonetta 2
            "low_supply": 1,  # mario kart world
            "niche": 0,
        }
        buy_soon_games = {r["game"] for r in buy_soon["rows"]}
        assert buy_soon_games == {"xenoblade 2"}
        assert "mario kart 8 deluxe" not in buy_soon_games
        assert "cheap shovelware" not in buy_soon_games

        # Verify Switch 2 tier & cover fallback
        sw2_tab = rarity.rarity(conn, rarity.RarityQuery(tab="low_supply"))
        sw2_row = next(r for r in sw2_tab["rows"] if r["game"] == "mario kart world")
        assert sw2_row["tier"] == "low_supply"
        assert sw2_row["platform"] == "SWITCH2"

        po_tab = rarity.rarity(conn, rarity.RarityQuery(tab="pre_owned"))
        po_row = next(r for r in po_tab["rows"] if r["game"] == "astral chain")
        assert po_row["tier"] == "pre_owned_only"
        assert po_row["image_url"] == "https://cdn.example/astral.jpg"
        assert "Pre-owned only in India" in po_row["reasons"]

        # Verify Restocked tab
        restocked = rarity.rarity(conn, rarity.RarityQuery(tab="restocked"))
        assert [r["game"] for r in restocked["rows"]] == ["metroid dread"]
        assert restocked["rows"][0]["tier"] == "restocked"
        assert "Back in stock (3 stores)" in restocked["rows"][0]["reasons"]

        # Verify Gone tab + import fallback chip (+30.98% customs: 4000 * 1.3098 = 5239)
        gone = rarity.rarity(conn, rarity.RarityQuery(tab="gone"))
        assert [r["game"] for r in gone["rows"]] == ["bayonetta 2"]
        gone_row = gone["rows"][0]
        assert gone_row["tier"] == "gone"
        assert gone_row["import_landed_price"] == round(4000.0 * rarity.IMPORT_CUSTOMS_MULTIPLIER)
        assert gone_row["cheaper_to_import"] is True
        assert any("Import fallback: ~₹5,239 incl. 31% customs (Play-Asia)" in c for c in gone_row["reasons"])

    def test_customs_duty_import_comparison_threshold(self, conn: sqlite3.Connection) -> None:
        ts = _add_run(conn, 1, days_ago=0, ok_stores=["gameloot", "nistore", "playasia"])

        # Case A: import * 1.3098 < india_price -> cheaper_to_import = True
        # 3000 * 1.3098 = 3929 < 4500
        g_cheap = _add_game(conn, "limited game a")
        l_a_in = _add_listing(conn, "gameloot", "a-in", g_cheap, "Limited Game A (Limited Run)", ts=ts)
        l_a_oos = _add_listing(conn, "nistore", "a-oos", g_cheap, "Limited Game A (Limited Run)", ts=ts)
        l_a_pa = _add_listing(conn, "playasia", "a-pa", g_cheap, "Limited Game A", ts=ts)
        _add_pp(conn, l_a_in, 1, ts, 4500.0, 1)
        _add_pp(conn, l_a_oos, 1, ts, 4500.0, 0)
        _add_pp(conn, l_a_pa, 1, ts, 3000.0, 1)

        # Case B: import * 1.3098 >= india_price -> cheaper_to_import = False
        # 3500 * 1.3098 = 4584 >= 4500 (even though raw 3500 < 4500!)
        g_exp = _add_game(conn, "limited game b")
        l_b_in = _add_listing(conn, "gameloot", "b-in", g_exp, "Limited Game B (LRG #99)", ts=ts)
        l_b_oos = _add_listing(conn, "nistore", "b-oos", g_exp, "Limited Game B (LRG #99)", ts=ts)
        l_b_pa = _add_listing(conn, "playasia", "b-pa", g_exp, "Limited Game B", ts=ts)
        _add_pp(conn, l_b_in, 1, ts, 4500.0, 1)
        _add_pp(conn, l_b_oos, 1, ts, 4500.0, 0)
        _add_pp(conn, l_b_pa, 1, ts, 3500.0, 1)
        conn.commit()

        res = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon"))
        by_game = {r["game"]: r for r in res["rows"]}

        row_a = by_game["limited game a"]
        assert row_a["limited_print"] is True
        assert "Limited print" in row_a["reasons"]
        assert row_a["import_landed_price"] == 3929
        assert row_a["cheaper_to_import"] is True
        assert any("Cheaper to import: ~₹3,929 incl. 31% customs (Play-Asia)" in c for c in row_a["reasons"])

        row_b = by_game["limited game b"]
        assert row_b["limited_print"] is True
        assert row_b["import_landed_price"] == 4584
        assert row_b["cheaper_to_import"] is False
        assert not any("Cheaper to import" in c for c in row_b["reasons"])

    def test_scalper_price_premium_and_amazon_outlier_guard(self, conn: sqlite3.Connection) -> None:
        ts1 = _add_run(conn, 1, days_ago=10, ok_stores=["gameloot", "nistore", "amazon_in"])
        ts2 = _add_run(conn, 2, days_ago=0, ok_stores=["gameloot", "nistore", "amazon_in"])

        # Corroborated price spike: 2 stores in run 1 (₹3000), 1 store left in run 2 at ₹4500 (+50%, +₹1500)
        g_corr = _add_game(conn, "fire emblem three houses", release_date="2019-07-26", publisher="Nintendo")
        l1 = _add_listing(conn, "gameloot", "fe-1", g_corr, "Fire Emblem Three Houses", ts=ts1)
        l2 = _add_listing(conn, "nistore", "fe-2", g_corr, "Fire Emblem Three Houses", ts=ts1)
        _add_pp(conn, l1, 1, ts1, 3000.0, 1)
        _add_pp(conn, l1, 2, ts2, 4500.0, 1)
        _add_pp(conn, l2, 1, ts1, 3100.0, 1)
        _add_pp(conn, l2, 2, ts2, 3100.0, 0)

        # Uncorroborated single-store Amazon.in outlier: only amazon_in ever carried it, spiked ₹3000 -> ₹7000
        g_amz = _add_game(conn, "amazon outlier game", release_date="2019-01-01", publisher="Nintendo")
        l_amz = _add_listing(conn, "amazon_in", "amz-1", g_amz, "Amazon Outlier Game", ts=ts1)
        _add_pp(conn, l_amz, 1, ts1, 3000.0, 1)
        _add_pp(conn, l_amz, 2, ts2, 7000.0, 1)
        conn.commit()

        res = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon"))
        by_game = {r["game"]: r for r in res["rows"]}

        fe_row = by_game["fire emblem three houses"]
        assert fe_row["price_premium_pct"] == 50.0
        assert any("⚠ +50% above tracked low (₹3,000)" in c for c in fe_row["reasons"])

        oop_by_game = {r["game"]: r for r in rarity.rarity(conn, rarity.RarityQuery(tab="oop"))["rows"]}
        assert "amazon outlier game" not in by_game
        assert "amazon outlier game" not in oop_by_game

    def test_new_launch_not_flagged_as_restocked(self, conn: sqlite3.Connection) -> None:
        _add_run(conn, 1, days_ago=7, ok_stores=["gameloot", "nistore"])
        ts2 = _add_run(conn, 2, days_ago=0, ok_stores=["gameloot", "nistore"])

        # Brand new game absent in run 1, appears at 2 stores in run 2 -> NOT restocked
        g_new = _add_game(conn, "brand new game")
        l1 = _add_listing(conn, "gameloot", "new-1", g_new, "Brand New Game", ts=ts2)
        l2 = _add_listing(conn, "nistore", "new-2", g_new, "Brand New Game", ts=ts2)
        _add_pp(conn, l1, 2, ts2, 4299.0, 1)
        _add_pp(conn, l2, 2, ts2, 4399.0, 1)
        conn.commit()

        res = rarity.rarity(conn, rarity.RarityQuery(tab="restocked"))
        assert res["total"] == 0
        assert res["rows"] == []

    def test_search_platform_sort_and_invalid_params(self, conn: sqlite3.Connection) -> None:
        ts = _add_run(conn, 1, days_ago=0, ok_stores=["gameloot", "nistore"])
        g1 = _add_game(conn, "alpha classic", release_date="2018-01-01", publisher="Nintendo")
        l1 = _add_listing(conn, "gameloot", "a1", g1, "Alpha Classic", ts=ts)
        l1_oos = _add_listing(conn, "nistore", "a1-oos", g1, "Alpha Classic", ts=ts)
        _add_pp(conn, l1, 1, ts, 4500.0, 1)
        _add_pp(conn, l1_oos, 1, ts, 4500.0, 0)

        g2 = _add_game(conn, "zebra classic", release_date="2020-01-01", publisher="Nintendo")
        l2 = _add_listing(conn, "gameloot", "z1", g2, "Zebra Classic", ts=ts)
        l2_oos = _add_listing(conn, "nistore", "z1-oos", g2, "Zebra Classic", ts=ts)
        _add_pp(conn, l2, 1, ts, 2500.0, 1)
        _add_pp(conn, l2_oos, 1, ts, 2500.0, 0)
        conn.commit()

        # Unknown tab/sort/platform fall back cleanly
        fallback = rarity.rarity(
            conn, rarity.RarityQuery(tab="bogus", platform="WII", sort="nonsense", direction="sideways")
        )
        assert fallback["total"] == 2

        # Search filter
        searched = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon", search="zebra"))
        assert [r["game"] for r in searched["rows"]] == ["zebra classic"]

        # Sort by price asc
        by_price = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon", sort="price", direction="asc"))
        assert [r["game"] for r in by_price["rows"]] == ["zebra classic", "alpha classic"]

        # Sort by age desc (oldest first)
        by_age = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon", sort="age", direction="desc"))
        assert [r["game"] for r in by_age["rows"]] == ["alpha classic", "zebra classic"]

        # Sort by title asc
        by_title = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon", sort="title", direction="asc"))
        assert [r["game"] for r in by_title["rows"]] == ["alpha classic", "zebra classic"]


class TestRarityEndpointsAndCloudGuard:
    def test_local_rarity_page_and_api_with_etag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in ("TRACKER_MODE", "TRACKER_PUBLIC_HOST", "TRACKER_ADMIN_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
        paths.data_dir.cache_clear()
        deps.reset()

        conn = db.connect(tmp_path / "local.db")
        db.ensure_schema(conn)
        launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=lambda _cmd: 99999)
        app = create_app(4173)
        app.dependency_overrides[deps.get_conn] = lambda: conn
        app.dependency_overrides[deps.get_launcher] = lambda: launcher

        try:
            with TestClient(app, base_url=PAGE_ORIGIN, headers={"Origin": PAGE_ORIGIN}) as client:
                page = client.get("/rarity")
                assert page.status_code == 200
                assert "Rarity Radar" in page.text

                api = client.get("/api/rarity?tab=invalid_tab&sort=unknown&platform=BAD")
                assert api.status_code == 200
                body = api.json()
                assert body["total"] == 0
                assert set(body["counts"].keys()) == set(rarity.VALID_TABS)
                assert "history_days" in body
                etag = api.headers.get("etag")
                assert etag

                cached = client.get(
                    "/api/rarity?tab=invalid_tab&sort=unknown&platform=BAD",
                    headers={"If-None-Match": etag},
                )
                assert cached.status_code == 304
        finally:
            conn.close()
            deps.reset()
            paths.data_dir.cache_clear()

    def test_cloud_guard_allows_public_rarity_routes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert "/rarity" in PUBLIC_GET
        assert "/api/rarity" in PUBLIC_GET

        monkeypatch.setenv("TRACKER_MODE", "cloud")
        monkeypatch.setenv("TRACKER_PUBLIC_HOST", CLOUD_HOST)
        monkeypatch.setenv("TRACKER_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
        paths.data_dir.cache_clear()
        deps.reset()

        conn = db.connect(tmp_path / "cloud.db")
        db.ensure_schema(conn)
        launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=lambda _cmd: 99999)
        app = create_app(4173)
        app.dependency_overrides[deps.get_conn] = lambda: conn
        app.dependency_overrides[deps.get_launcher] = lambda: launcher

        try:
            with TestClient(app, base_url=CLOUD_ORIGIN) as client:
                assert client.get("/rarity").status_code == 200
                api = client.get("/api/rarity")
                assert api.status_code == 200
                assert api.json()["total"] == 0
        finally:
            conn.close()
            deps.reset()
            paths.data_dir.cache_clear()

    def test_scalper_store_exclusion_and_bundle_price_cap(self, tmp_path: Path) -> None:
        conn = db.connect(tmp_path / "guards.db")
        db.ensure_schema(conn)
        now = db.now_iso()
        conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (now, now))
        for sid, name in (
            ("mcubegames", "Mcube"),
            ("gamebot", "GameBot"),
            ("amazon_in", "Amazon.in"),
            ("designinfo", "DesignInfo"),
        ):
            conn.execute(
                "INSERT INTO store VALUES (?, ?, 'https://x.in', 'SHOPIFY', 'INR', 2, 1)", (sid, name)
            )
            conn.execute("INSERT INTO run_store VALUES (1, ?, 'ok', 1, 10, NULL)", (sid,))

        # Game with 2 normal retail stores + 1 ₹15,123 Amazon scalper + 1 OOS store -> flagged!
        conn.execute(
            "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
            "VALUES (1, 'mystery dungeon', 'SWITCH', 'IN', '2020-03-06', 'Nintendo')"
        )
        for lid, sid, price, stock in (
            (1, "mcubegames", 4599.0, 1),
            (2, "gamebot", 5599.0, 1),
            (3, "amazon_in", 15123.0, 1),
            (4, "designinfo", 4999.0, 0),
        ):
            conn.execute(
                "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
                "condition, first_seen, last_seen) VALUES (?, ?, ?, 1, 'https://x.in/p', 'Mystery Dungeon', "
                "'SWITCH', 'IN', 'NEW', ?, ?)",
                (lid, sid, f"s{lid}", now, now),
            )
            conn.execute(
                "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                "native_price, inr_price, in_stock) VALUES (?, 1, ?, 'INR', ?, ?, ?)",
                (lid, now, price, price, stock),
            )

        # ₹59,990 console bundle must be excluded from Buy Soon.
        conn.execute(
            "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
            "VALUES (2, 'console bundle', 'SWITCH2', 'IN', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
            "condition, first_seen, last_seen) VALUES (5, 'mcubegames', 'b1', 2, 'https://x.in/b', "
            "'Console Bundle', 'SWITCH2', 'IN', 'NEW', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
            "native_price, inr_price, in_stock) VALUES (5, 1, ?, 'INR', 59990.0, 59990.0, 1)",
            (now,),
        )

        bs = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon"))
        games = {r["game"] for r in bs["rows"]}
        assert "mystery dungeon" in games
        assert "console bundle" not in games
        conn.close()

    def test_excludes_collector_dual_pack_and_redundant_deluxe_editions(self, tmp_path: Path) -> None:
        conn = db.connect(tmp_path / "editions.db")
        db.ensure_schema(conn)
        now = db.now_iso()
        conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (now, now))
        for sid in ("s1", "s2", "s3", "s4"):
            conn.execute(
                "INSERT INTO store VALUES (?, ?, 'https://x.in', 'SHOPIFY', 'INR', 2, 1)", (sid, sid)
            )
            conn.execute("INSERT INTO run_store VALUES (1, ?, 'ok', 1, 10, NULL)", (sid,))

        # Base game widely available at 3 stores; Deluxe at 1 store + 1 OOS should be skipped.
        # Collector's & Dual Pack should always be skipped; standalone Disgaea 5 Complete kept.
        for gid, key, rd in (
            (1, "shinobi", "2020-01-01"),
            (2, "shinobi deluxe", "2020-01-01"),
            (3, "zelda collectors", "2020-01-01"),
            (4, "pokemon dual pack", "2020-01-01"),
            (5, "disgaea 5 complete", "2017-05-23"),
        ):
            conn.execute(
                "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
                "VALUES (?, ?, 'SWITCH', 'IN', ?, 'Nintendo')",
                (gid, key, rd),
            )
        lid = 1
        for sid in ("s1", "s2", "s3"):
            conn.execute(
                "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
                "condition, first_seen, last_seen) VALUES (?, ?, ?, 1, 'https://x.in/p', 'Shinobi', "
                "'SWITCH', 'IN', 'NEW', ?, ?)",
                (lid, sid, f"k{lid}", now, now),
            )
            conn.execute(
                "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                "native_price, inr_price, in_stock) VALUES (?, 1, ?, 'INR', 3999.0, 3999.0, 1)",
                (lid, now),
            )
            lid += 1
        for gid, title in (
            (2, "Shinobi Deluxe"),
            (3, "Zelda Collectors"),
            (4, "Pokemon Dual Pack"),
            (5, "Disgaea 5 Complete"),
        ):
            for sid, stock in (("s1", 1), ("s4", 0)):
                conn.execute(
                    "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
                    "condition, first_seen, last_seen) VALUES (?, ?, ?, ?, 'https://x.in/p', ?, "
                    "'SWITCH', 'IN', 'NEW', ?, ?)",
                    (lid, sid, f"k{lid}", gid, title, now, now),
                )
                conn.execute(
                    "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                    "native_price, inr_price, in_stock) VALUES (?, 1, ?, 'INR', 4499.0, 4499.0, ?)",
                    (lid, now, stock),
                )
                lid += 1

        bs = rarity.rarity(conn, rarity.RarityQuery(tab="buy_soon"))
        games = {r["game"] for r in bs["rows"]}
        assert "disgaea 5 complete" in games
        assert "shinobi deluxe" not in games
        assert "zelda collectors" not in games
        assert "pokemon dual pack" not in games
        conn.close()

    def test_pre_owned_only_suppressed_when_india_new_sibling_exists(self, tmp_path: Path) -> None:
        conn = db.connect(tmp_path / "sibling_new.db")
        db.ensure_schema(conn)
        now = db.now_iso()
        conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (now, now))
        conn.execute("INSERT INTO store VALUES ('cex', 'CeX', 'https://x.in', 'SHOPIFY', 'INR', 2, 1)")
        conn.execute("INSERT INTO store VALUES ('mcube', 'Mcube', 'https://y.in', 'SHOPIFY', 'INR', 2, 1)")
        conn.execute("INSERT INTO run_store VALUES (1, 'cex', 'ok', 2, 10, NULL)")
        conn.execute("INSERT INTO run_store VALUES (1, 'mcube', 'ok', 2, 10, NULL)")

        for gid, key in (
            (1, "fifa 20"),
            (2, "fifa 20 legacy"),
            (3, "payday 2"),
            (4, "splatoon"),
            (5, "splatoon 2"),
        ):
            conn.execute(
                "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
                "VALUES (?, ?, 'SWITCH', 'IN', '2019-09-27', 'EA')",
                (gid, key),
            )
        # FIFA 20 PRE_OWNED + FIFA 20 Legacy NEW -> FIFA 20 must NOT be Pre-Owned Only.
        # Payday 2 PRE_OWNED with no NEW sibling -> stays Pre-Owned Only.
        # Splatoon PRE_OWNED + Splatoon 2 NEW (digit diff) -> stays Pre-Owned Only.
        for lid, sid, gid, title, cond in (
            (1, "cex", 1, "FIFA 20", "PRE_OWNED"),
            (2, "mcube", 2, "FIFA 20 Legacy", "NEW"),
            (3, "cex", 3, "Payday 2", "PRE_OWNED"),
            (4, "cex", 4, "Splatoon", "PRE_OWNED"),
            (5, "mcube", 5, "Splatoon 2", "NEW"),
        ):
            conn.execute(
                "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
                "condition, first_seen, last_seen) VALUES (?, ?, ?, ?, 'https://x.in/p', ?, "
                "'SWITCH', 'IN', ?, ?, ?)",
                (lid, sid, f"k{lid}", gid, title, cond, now, now),
            )
            conn.execute(
                "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                "native_price, inr_price, in_stock) VALUES (?, 1, ?, 'INR', 2499.0, 2499.0, 1)",
                (lid, now),
            )

        pre = rarity.rarity(conn, rarity.RarityQuery(tab="pre_owned"))
        games = {r["game"] for r in pre["rows"]}
        assert "fifa 20" not in games
        assert "payday 2" in games
        assert "splatoon" in games
        conn.close()

    def test_switch2_shortened_misfile_suppressed_under_all_and_switch_filter(self, tmp_path: Path) -> None:
        conn = db.connect(tmp_path / "sw2_shortened.db")
        db.ensure_schema(conn)
        now = db.now_iso()
        conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (now, now))
        for sid in ("cex", "mcube", "gts", "e2z", "mx2"):
            conn.execute(
                "INSERT INTO store VALUES (?, ?, 'https://x.in', 'SHOPIFY', 'INR', 2, 1)",
                (sid, sid),
            )
            conn.execute("INSERT INTO run_store VALUES (1, ?, 'ok', 2, 10, NULL)", (sid,))

        conn.execute(
            "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
            "VALUES (1, 'devil may cry 5', 'SWITCH', 'IN', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
            "VALUES (2, 'devil may cry 5 devil hunter', 'SWITCH2', 'IN', NULL, 'Capcom')"
        )
        conn.execute(
            "INSERT INTO game (id, canonical_title, platform, region, release_date, publisher) "
            "VALUES (3, 'payday 2', 'SWITCH', 'IN', NULL, NULL)"
        )

        # CeX misfiles Switch 2 exclusive under Switch 1 with a shortened title.
        conn.execute(
            "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
            "condition, first_seen, last_seen) VALUES (1, 'cex', 'k1', 1, 'https://x.in/1', "
            "'Devil May Cry 5', 'SWITCH', 'IN', 'PRE_OWNED', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
            "native_price, inr_price, in_stock) VALUES (1, 1, ?, 'INR', 2800.0, 2800.0, 1)",
            (now,),
        )
        # 4 India stores carry the Switch 2 edition.
        for lid, sid in enumerate(("mcube", "gts", "e2z", "mx2"), start=2):
            conn.execute(
                "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
                "condition, first_seen, last_seen) VALUES (?, ?, ?, 2, 'https://x.in/2', "
                "'Devil May Cry 5 Devil Hunter Edition', 'SWITCH2', 'IN', 'NEW', ?, ?)",
                (lid, sid, f"k{lid}", now, now),
            )
            conn.execute(
                "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
                "native_price, inr_price, in_stock) VALUES (?, 1, ?, 'INR', 3999.0, 3999.0, 1)",
                (lid, now),
            )
        # Genuine 1-store Switch 1 pre-owned game stays visible.
        conn.execute(
            "INSERT INTO listing (id, store_id, sku, game_id, url, raw_title, platform, region, "
            "condition, first_seen, last_seen) VALUES (10, 'cex', 'k10', 3, 'https://x.in/10', "
            "'Payday 2', 'SWITCH', 'IN', 'PRE_OWNED', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO price_point (listing_id, run_id, captured_at, native_currency, "
            "native_price, inr_price, in_stock) VALUES (10, 1, ?, 'INR', 2499.0, 2499.0, 1)",
            (now,),
        )

        for plat in ("ALL", "SWITCH"):
            pre = rarity.rarity(conn, rarity.RarityQuery(tab="pre_owned", platform=plat))
            games = {r["game"] for r in pre["rows"]}
            assert "devil may cry 5" not in games
            assert "payday 2" in games
        conn.close()
