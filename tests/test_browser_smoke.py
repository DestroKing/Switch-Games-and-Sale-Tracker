"""Deterministic Playwright Chromium smoke tests for the dashboard UI.

Spins up the real FastAPI app on an ephemeral localhost port backed by an
isolated temporary SQLite database and watchlist file. Never touches the user's
real data directory and never spawns background collector/probe/fx/cover runs.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, Response, expect, sync_playwright

from switch_tracker import paths
from switch_tracker.core import db, matcher
from switch_tracker.web import deps
from switch_tracker.web.app import create_app
from switch_tracker.web.runs import PidLock, RunLauncher


def _bind_ephemeral_socket() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    return sock, int(sock.getsockname()[1])


def _seed_fixture_db(tmp_path: Path) -> Path:
    """Populate an isolated tracker.db + watchlist.local.json with fresh data."""
    db_path = tmp_path / "tracker.db"
    conn = db.connect(db_path)
    db.ensure_schema(conn)

    now = datetime.now(UTC)
    run1_at = (now - timedelta(hours=18)).isoformat(timespec="seconds")
    run2_at = (now - timedelta(hours=2)).isoformat(timespec="seconds")

    # 1 Indian store (nistore) + 1 import store (playasia, ships_from_abroad=True).
    conn.execute(
        "INSERT INTO store (id, name, base_url, kind, currency, tier, enabled) "
        "VALUES ('nistore', 'NI Gaming Store', 'https://nistore.in', 'WOOCOMMERCE', 'INR', 2, 1)"
    )
    conn.execute(
        "INSERT INTO store (id, name, base_url, kind, currency, tier, enabled) "
        "VALUES ('playasia', 'Play-Asia', 'https://www.play-asia.com', 'BROWSER', 'USD', 2, 1)"
    )

    conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (run1_at, run1_at))
    conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (2, ?, ?)", (run2_at, run2_at))
    for run_id in (1, 2):
        conn.execute(
            "INSERT INTO run_store (run_id, store_id, status, listings_found, duration_ms) "
            "VALUES (?, 'nistore', 'ok', 2, 120)",
            (run_id,),
        )
        conn.execute(
            "INSERT INTO run_store (run_id, store_id, status, listings_found, duration_ms) "
            "VALUES (?, 'playasia', 'ok', 2, 240)",
            (run_id,),
        )

    listings = [
        (
            1,
            "nistore",
            "zelda-ni",
            "https://nistore.in/product/zelda-totk",
            "The Legend of Zelda: Tears of the Kingdom - Nintendo Switch",
            "SWITCH",
            "IN",
            "NEW",
        ),
        (
            2,
            "playasia",
            "zelda-pa",
            "https://www.play-asia.com/zelda-totk/13/70f",
            "The Legend of Zelda: Tears of the Kingdom (US) - Nintendo Switch",
            "SWITCH",
            "US",
            "NEW",
        ),
        (
            3,
            "nistore",
            "hades-ni",
            "https://nistore.in/product/hades-switch",
            "Hades - Nintendo Switch",
            "SWITCH",
            "IN",
            "NEW",
        ),
        (
            4,
            "playasia",
            "xeno-pa",
            "https://www.play-asia.com/xenoblade-x/13/70g",
            "Xenoblade Chronicles X Definitive Edition - Nintendo Switch",
            "SWITCH",
            "US",
            "NEW",
        ),
    ]
    for lid, store_id, sku, url, title, platform, region, condition in listings:
        conn.execute(
            "INSERT INTO listing "
            "(id, store_id, sku, url, raw_title, platform, region, condition, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (lid, store_id, sku, url, title, platform, region, condition, run1_at, run2_at),
        )

    # Zelda has 2+ price points across runs at both stores so the SVG chart renders.
    price_points = [
        (1, 1, run1_at, "INR", 4999.0, 4999.0, 1),
        (1, 2, run2_at, "INR", 4499.0, 4499.0, 1),
        (2, 1, run1_at, "USD", 59.99, 5100.0, 1),
        (2, 2, run2_at, "USD", 54.99, 4700.0, 1),
        (3, 2, run2_at, "INR", 2999.0, 2999.0, 1),
        (4, 2, run2_at, "USD", 59.99, 5200.0, 1),
    ]
    for lid, run_id, ts, currency, native_price, inr_price, in_stock in price_points:
        conn.execute(
            "INSERT INTO price_point "
            "(listing_id, run_id, captured_at, native_currency, native_price, inr_price, in_stock) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (lid, run_id, ts, currency, native_price, inr_price, in_stock),
        )

    matcher.rematch(conn)
    zelda_row = conn.execute(
        "SELECT canonical_title FROM game WHERE canonical_title LIKE '%zelda%'"
    ).fetchone()
    assert zelda_row is not None
    zelda_key = str(zelda_row["canonical_title"])
    conn.commit()
    conn.close()

    watchlist_file = tmp_path / "watchlist.local.json"
    watchlist_file.write_text(
        json.dumps(
            [
                {
                    "game": zelda_key,
                    "platform": "SWITCH",
                    "target": 4600.0,
                    "condition": "ANY",
                    "shops": "ALL",
                }
            ]
        ),
        encoding="utf-8",
    )
    return db_path


def _run_live_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cloud: bool = False
) -> Iterator[str]:
    """Run the real FastAPI dashboard on an ephemeral port against tmp_path."""
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    deps.reset()

    db_path = _seed_fixture_db(tmp_path)
    conn = db.connect(db_path)
    sock: socket.socket | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:

        def forbid_spawn(command: list[str]) -> int:
            raise AssertionError(f"Browser smoke test must never spawn a worker: {command}")

        launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=forbid_spawn, db_lock=deps.db_lock)

        sock, port = _bind_ephemeral_socket()
        if cloud:
            monkeypatch.setenv("TRACKER_MODE", "cloud")
            monkeypatch.setenv("TRACKER_PUBLIC_HOST", f"127.0.0.1:{port}")
            monkeypatch.setenv("TRACKER_ADMIN_TOKEN", "0123456789abcdefghijklmnopqrstuvwxyzABCD")
        else:
            for var in ("TRACKER_MODE", "TRACKER_PUBLIC_HOST", "TRACKER_ADMIN_TOKEN"):
                monkeypatch.delenv(var, raising=False)

        app = create_app(port)
        app.dependency_overrides[deps.get_conn] = lambda: conn
        app.dependency_overrides[deps.get_launcher] = lambda: launcher

        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("uvicorn test server exited before starting")
            time.sleep(0.05)
        assert server.started, "uvicorn test server did not start within 10s"

        yield f"http://127.0.0.1:{port}"
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5)
        if sock is not None:
            sock.close()
        conn.close()
        deps.reset()
        paths.data_dir.cache_clear()


@pytest.fixture
def live_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from _run_live_server(tmp_path, monkeypatch, cloud=False)


@pytest.fixture
def cloud_live_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from _run_live_server(tmp_path, monkeypatch, cloud=True)


@pytest.fixture(scope="module")
def chromium_browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


class _NetworkAudit:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.bad_responses: list[tuple[int, str]] = []
        self.js_modules: dict[str, list[int]] = {}
        self.game_history_statuses: list[int] = []
        self.requested_paths: list[str] = []

    def attach(self, page: Page) -> None:
        page.on("console", lambda msg: self.console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        page.on("response", self._on_response)

    def _on_response(self, response: Response) -> None:
        url = response.url
        if url != self.base_url and not url.startswith(f"{self.base_url}/"):
            return
        parsed = urlparse(url)
        self.requested_paths.append(parsed.path)
        if response.status >= 400:
            self.bad_responses.append((response.status, url))
        if parsed.path.startswith("/static/js/") and parsed.path.endswith(".js"):
            self.js_modules.setdefault(parsed.path, []).append(response.status)
        if parsed.path == "/api/game-history":
            self.game_history_statuses.append(response.status)

    def assert_clean(self, *, require_main: bool = True) -> None:
        assert self.console_errors == [], f"Console errors: {self.console_errors}"
        assert self.page_errors == [], f"Uncaught page errors: {self.page_errors}"
        assert self.bad_responses == [], f"Local HTTP >= 400 responses: {self.bad_responses}"
        if require_main:
            assert "/static/js/main.js" in self.js_modules
            assert len(self.js_modules) >= 10, (
                f"Expected all ES modules loaded, got: {sorted(self.js_modules)}"
            )
        for path, statuses in self.js_modules.items():
            assert statuses[0] == 200, f"Initial load of {path} did not return 200: {statuses}"
            assert all(s in (200, 304) for s in statuses), f"Unexpected status for {path}: {statuses}"


def _assert_no_horizontal_overflow(page: Page) -> None:
    metrics = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })"
    )
    assert metrics["scrollWidth"] <= metrics["innerWidth"], f"Horizontal overflow detected: {metrics}"


def _run_core_dashboard_flow(page: Page, base_url: str, audit: _NetworkAudit) -> None:
    page.goto(base_url, wait_until="networkidle")

    # Games view renders all 3 matched games and the seeded watchlist entry.
    # Local/admin mode keeps In stock only unchecked by default.
    expect(page.locator("header.topbar h1")).to_contain_text("SwitchDeals India")
    expect(page.locator("#stock")).not_to_be_checked()
    game_rows = page.locator("#list table.table-games tbody tr")
    expect(game_rows).to_have_count(3)
    expect(page.locator("#watch")).to_contain_text("Zelda")
    _assert_no_horizontal_overflow(page)

    # Theme toggle switches to light theme, persists across reload, and toggles back cleanly.
    theme_btn = page.locator("#themeToggle")
    expect(theme_btn).to_be_visible()
    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
    theme_btn.click()
    assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
    expect(theme_btn).to_have_attribute("aria-pressed", "true")
    page.reload(wait_until="networkidle")
    assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
    _assert_no_horizontal_overflow(page)
    theme_btn.click()
    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

    # Quick-filter preset pill toggles India-only filter (3 -> 2 -> 3).
    india_pill = page.locator('#quickPills button[data-pill="india"]')
    expect(india_pill).to_be_visible()
    india_pill.click()
    expect(india_pill).to_have_attribute("aria-pressed", "true")
    expect(game_rows).to_have_count(2)
    india_pill.click()
    expect(india_pill).to_have_attribute("aria-pressed", "false")
    expect(game_rows).to_have_count(3)

    # Grid layout toggle renders .games-grid .game-card, opens drawer, and has zero overflow.
    page.locator('#layout button[data-v="grid"]').click()
    game_cards = page.locator("#list .games-grid .game-card")
    expect(game_cards).to_have_count(3)
    assert "layout=grid" in page.url
    _assert_no_horizontal_overflow(page)

    page.locator("#list .games-grid button.open-drawer", has_text="Zelda").first.click()
    grid_dialog = page.locator("dialog#gameDrawer")
    expect(grid_dialog).to_be_visible()
    expect(page.locator("#drawerChart svg.history-svg")).to_be_visible()
    page.keyboard.press("Escape")
    expect(grid_dialog).to_be_hidden()

    # Switch back to Table layout for remaining assertions.
    page.locator('#layout button[data-v="table"]').click()
    expect(game_rows).to_have_count(3)

    # Expand the mobile filter drawer on narrow viewports so secondary filters are clickable.
    mobile_toggle = page.locator("#mobileFiltersToggle")
    if mobile_toggle.is_visible():
        mobile_toggle.click()
        expect(mobile_toggle).to_have_attribute("aria-expanded", "true")

    # Every listing view renders all 4 listings.
    page.locator('#view button[data-v="listings"]').click()
    listing_rows = page.locator("#list table.table-listings tbody tr")
    expect(listing_rows).to_have_count(4)
    _assert_no_horizontal_overflow(page)

    # Switch back to Games view.
    page.locator('#view button[data-v="games"]').click()
    expect(game_rows).to_have_count(3)

    # India only narrows out the import-only game (3 -> 2).
    page.locator('#shops button[data-v="INDIA"]').click()
    expect(game_rows).to_have_count(2)

    # Search further narrows to Zelda (2 -> 1) and persists across reload.
    page.locator("#q").fill("zelda")
    expect(game_rows).to_have_count(1)
    expect(game_rows.first).to_contain_text("Zelda")

    page.reload(wait_until="networkidle")
    if mobile_toggle.is_visible():
        mobile_toggle.click()
    expect(page.locator('#shops button[data-v="INDIA"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#q")).to_have_value("zelda")
    expect(page.locator("#list table.table-games tbody tr")).to_have_count(1)

    # Reset filters back to all 3 games.
    page.locator("#reset").click()
    expect(game_rows).to_have_count(3)

    # Game Detail Drawer: click title, verify /api/game-history 200,
    # SVG chart + offers table render, and Escape restores focus.
    trigger = page.locator("button.open-drawer", has_text="Zelda").first
    trigger.click()

    dialog = page.locator("dialog#gameDrawer")
    expect(dialog).to_be_visible()
    assert dialog.evaluate("el => el.open") is True
    expect(page.locator("#drawerChart svg.history-svg")).to_be_visible()
    expect(page.locator("#drawerOffers table.drawer-offers tbody tr")).to_have_count(2)
    assert audit.game_history_statuses and all(s == 200 for s in audit.game_history_statuses)

    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    assert dialog.evaluate("el => el.open") is False
    focused_restored = page.evaluate(
        "() => document.activeElement instanceof HTMLButtonElement && "
        "document.activeElement.classList.contains('open-drawer') && "
        "(document.activeElement.textContent || '').includes('Zelda')"
    )
    assert focused_restored, "Closing the drawer with Escape did not restore focus to the triggering button"

    _assert_no_horizontal_overflow(page)
    audit.assert_clean()


def test_dashboard_smoke_desktop(live_server: str, chromium_browser: Browser) -> None:
    context = chromium_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        audit = _NetworkAudit(live_server)
        audit.attach(page)
        _run_core_dashboard_flow(page, live_server, audit)

        # In desktop Games view (both Table and Grid), the sort dropdown is visible and re-orders cleanly.
        sort_select = page.locator("#mobileSort")
        expect(sort_select).to_be_visible()
        page.locator('#layout button[data-v="grid"]').click()
        expect(sort_select).to_be_visible()
        first_card = page.locator("#list .games-grid .game-card-title").first
        expect(first_card).to_contain_text("Zelda")
        sort_select.select_option("deal:desc")
        expect(sort_select).to_have_value("deal:desc")
        sort_select.select_option("price:asc")
        expect(first_card).to_contain_text("Hades")
        sort_select.select_option("price:desc")
        expect(first_card).to_contain_text("Xenoblade")
        page.locator('#layout button[data-v="table"]').click()
        expect(sort_select).to_be_visible()
        # In desktop Every listing view, column headers handle all sorts so #mobileSort hides.
        page.locator('#view button[data-v="listings"]').click()
        expect(sort_select).to_be_hidden()
        page.locator('#view button[data-v="games"]').click()
        expect(sort_select).to_be_visible()

        _assert_no_horizontal_overflow(page)
        audit.assert_clean()
    finally:
        context.close()


def test_dashboard_smoke_mobile(live_server: str, chromium_browser: Browser) -> None:
    context = chromium_browser.new_context(viewport={"width": 390, "height": 844})
    try:
        page = context.new_page()
        audit = _NetworkAudit(live_server)
        audit.attach(page)
        _run_core_dashboard_flow(page, live_server, audit)

        # Mobile sort control is visible and defaults to Most stores (offers:desc), matching public mode.
        mobile_sort = page.locator("#mobileSort")
        expect(mobile_sort).to_be_visible()
        expect(mobile_sort).to_have_value("offers:desc")
        first_title = page.locator("#list table.table-games tbody tr button.open-drawer").first
        expect(first_title).to_contain_text("Zelda")

        mobile_sort.select_option("price:asc")
        expect(first_title).to_contain_text("Hades")

        mobile_sort.select_option("price:desc")
        expect(first_title).to_contain_text("Xenoblade")

        _assert_no_horizontal_overflow(page)
        audit.assert_clean()
    finally:
        context.close()


def test_cloud_anonymous_local_watchlist(cloud_live_server: str, chromium_browser: Browser) -> None:
    context = chromium_browser.new_context(viewport={"width": 390, "height": 844})
    try:
        page = context.new_page()
        audit = _NetworkAudit(cloud_live_server)
        audit.attach(page)

        page.goto(cloud_live_server, wait_until="networkidle")

        # Admin controls, Collector, and run status must not be rendered in anonymous cloud mode.
        expect(page.locator('[data-action="collect"]')).to_have_count(0)
        expect(page.locator('[data-action="covers"]')).to_have_count(0)
        expect(page.locator("#collectorHead")).to_have_count(0)
        expect(page.locator("#runStatus")).to_have_count(0)
        expect(page.locator("#stats a.stat")).to_have_count(3)

        # Games + Search sit above the fold, ahead of Movers.
        expect(page.locator("#q")).to_be_visible()
        listings_y, movers_y = page.evaluate(
            "() => [document.getElementById('listingsSection').getBoundingClientRect().top, "
            "document.getElementById('moversSection').getBoundingClientRect().top]"
        )
        assert listings_y < movers_y, f"Expected Games above Movers, got {listings_y} vs {movers_y}"
        assert listings_y < 600, f"Expected Games section above the fold, got y={listings_y}"

        # Default public sort is Most stores (offers:desc), so multi-store Zelda leads.
        expect(page.locator("#mobileSort")).to_have_value("offers:desc")
        first_game = page.locator("#list table.table-games tbody tr button.open-drawer").first
        expect(first_game).to_contain_text("Zelda")

        # Mobile filter drawer starts collapsed and toggles cleanly.
        filters_toggle = page.locator("#mobileFiltersToggle")
        filters_drawer = page.locator("#toolbarFilters")
        expect(filters_toggle).to_be_visible()
        expect(filters_toggle).to_have_attribute("aria-expanded", "false")
        expect(filters_drawer).to_be_hidden()
        filters_toggle.click()
        expect(filters_toggle).to_have_attribute("aria-expanded", "true")
        expect(filters_drawer).to_be_visible()
        filters_toggle.click()
        expect(filters_toggle).to_have_attribute("aria-expanded", "false")
        expect(filters_drawer).to_be_hidden()

        # Compact Watchlist bar when empty: Import visible, Export hidden, no empty box.
        expect(page.locator("#watchLocalBar")).to_be_visible()
        expect(page.locator("#watchLocalBar")).to_contain_text(
            "Watchlist (0) — Star any game to track prices locally"
        )
        expect(page.locator("#watchExport")).to_be_hidden()
        expect(page.locator("#watchImport")).to_be_visible()

        # Games load and Watchlist starts empty (never reads server watchlist.local.json).
        # Anonymous cloud visitors default to In stock only with a clean URL.
        expect(page.locator("#stock")).to_be_checked()
        assert "in_stock" not in page.url
        expect(page.locator("#list table.table-games tbody tr")).to_have_count(3)

        # Today's Best Drops spotlight renders top in-stock drops sorted by drop %.
        spotlight = page.locator("#movers .drops-spotlight")
        expect(spotlight).to_be_visible()
        drop_cards = spotlight.locator("a.drop-card")
        expect(drop_cards).to_have_count(2)
        expect(drop_cards.nth(0)).to_contain_text("Zelda")
        expect(drop_cards.nth(0)).to_contain_text("4,499")
        expect(drop_cards.nth(0)).to_contain_text("-10%")
        expect(drop_cards.nth(1)).to_contain_text("Play-Asia")
        expect(drop_cards.nth(1)).to_contain_text("-8%")
        _assert_no_horizontal_overflow(page)

        # Clicking Watch on Hades adds it to localStorage, expands Watchlist, and shows Export.
        hades_row = page.locator("#list table.table-games tbody tr", has_text="Hades")
        hades_watch = hades_row.locator("button.watch")
        expect(hades_watch).to_contain_text("☆ Watch")
        hades_watch.click()

        expect(hades_watch).to_contain_text("★ Watching")
        expect(page.locator("#watch")).to_contain_text("Hades")
        expect(page.locator("#watchExport")).to_be_visible()
        expect(page.locator("#watchLocalBar")).to_contain_text(
            "Saved in this browser only — export/import JSON to move devices."
        )
        stored = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert len(stored) == 1
        assert stored[0]["platform"] == "SWITCH"
        assert "hades" in stored[0]["game"].lower()

        # Persists across a full reload.
        page.reload(wait_until="networkidle")
        expect(page.locator("#watch")).to_contain_text("Hades")
        expect(page.locator("#watchExport")).to_be_visible()
        expect(
            page.locator("#list table.table-games tbody tr", has_text="Hades").locator("button.watch")
        ).to_contain_text("★ Watching")
        _assert_no_horizontal_overflow(page)

        # Editing target price and toggling condition persist to localStorage cleanly.
        target_input = page.locator("#watch input.target").first
        target_input.fill("3200")
        target_input.press("Enter")
        expect(page.locator("#watchNote")).to_contain_text("3,200")
        stored_target = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert stored_target[0]["target"] == 3200

        # Removing from Watchlist clears localStorage & hides Export, and Undo restores it.
        page.locator("#watch button.unwatch").first.click()
        expect(page.locator("#watchExport")).to_be_hidden()
        expect(page.locator("#watchLocalBar")).to_contain_text("Watchlist (0)")
        page.locator("#undoWatch").click()
        expect(page.locator("#watch")).to_contain_text("Hades")
        expect(page.locator("#watchExport")).to_be_visible()

        # Invalid JSON import is rejected; valid JSON import merges into localStorage.
        page.locator("#watchImportFile").set_input_files(
            {"name": "bad.json", "mimeType": "application/json", "buffer": b"{not-json"}
        )
        expect(page.locator("#watchNote")).to_contain_text("Import failed")

        import_payload = json.dumps(
            [{"game": "hades", "platform": "SWITCH", "target": 2500, "condition": "NEW", "shops": "INDIA"}]
        ).encode("utf-8")
        page.locator("#watchImportFile").set_input_files(
            {"name": "watchlist.json", "mimeType": "application/json", "buffer": import_payload}
        )
        expect(page.locator("#watchNote")).to_contain_text("Imported 1 watched game")
        stored_imported = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert len(stored_imported) == 1
        assert stored_imported[0]["target"] == 2500
        assert stored_imported[0]["condition"] == "NEW"
        assert stored_imported[0]["shops"] == "INDIA"

        # Clean up via Remove.
        page.locator("#watch button.unwatch").first.click()
        expect(page.locator("#watchExport")).to_be_hidden()
        expect(page.locator("#watchLocalBar")).to_contain_text("Watchlist (0)")
        stored_after = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert stored_after == []

        # Unchecking In stock only persists as ?in_stock=0 across reloads; re-checking restores clean URL.
        filters_toggle.click()
        expect(filters_drawer).to_be_visible()
        page.locator("#stock").uncheck()
        expect(page).to_have_url(re.compile(r"[?&]in_stock=0(?:&|$)"))
        page.reload(wait_until="networkidle")
        expect(page.locator("#stock")).not_to_be_checked()
        assert "in_stock=0" in page.url
        filters_toggle.click()
        expect(filters_drawer).to_be_visible()
        page.locator("#stock").check()
        expect(page).not_to_have_url(re.compile(r"in_stock="))

        # Anonymous cloud mode must never call admin-only endpoints.
        assert "/api/watchlist" not in audit.requested_paths
        assert "/api/schedule" not in audit.requested_paths

        _assert_no_horizontal_overflow(page)
        audit.assert_clean()
    finally:
        context.close()


def _seed_rarity_fixture_db(tmp_path: Path) -> Path:
    """Populate an isolated tracker.db with games covering all 6 Rarity Radar tabs."""
    db_path = tmp_path / "tracker.db"
    conn = db.connect(db_path)
    db.ensure_schema(conn)

    now = datetime.now(UTC)
    run1_at = (now - timedelta(days=5)).isoformat(timespec="seconds")
    run2_at = (now - timedelta(hours=2)).isoformat(timespec="seconds")

    stores = [
        ("gameloot", "GameLoot", "https://gameloot.in", "WOOCOMMERCE", "INR", 2, 1),
        ("nistore", "NI Gaming Store", "https://nistore.in", "WOOCOMMERCE", "INR", 2, 1),
        ("nekavo", "NEKAVO", "https://nekavo.com", "WOOCOMMERCE", "INR", 2, 1),
        ("playasia", "Play-Asia", "https://www.play-asia.com", "PLAYASIA", "USD", 3, 1),
    ]
    conn.executemany("INSERT INTO store VALUES (?, ?, ?, ?, ?, ?, ?)", stores)

    conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)", (run1_at, run1_at))
    conn.execute("INSERT INTO run (id, started_at, finished_at) VALUES (2, ?, ?)", (run2_at, run2_at))
    for run_id in (1, 2):
        for sid in ("gameloot", "nistore", "nekavo", "playasia"):
            conn.execute(
                "INSERT INTO run_store (run_id, store_id, status, listings_found, duration_ms) "
                "VALUES (?, ?, 'ok', 5, 100)",
                (run_id, sid),
            )

    def add_game(title: str, platform: str, release_date: str | None, publisher: str | None) -> int:
        cur = conn.execute(
            "INSERT INTO game (canonical_title, platform, region, release_date, publisher) "
            "VALUES (?, ?, 'IN', ?, ?)",
            (title, platform, release_date, publisher),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def add_listing(
        store_id: str,
        sku: str,
        game_id: int,
        raw_title: str,
        *,
        platform: str = "SWITCH",
        condition: str = "NEW",
    ) -> int:
        cur = conn.execute(
            "INSERT INTO listing "
            "(store_id, sku, game_id, url, raw_title, platform, region, condition, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, 'IN', ?, ?, ?)",
            (
                store_id,
                sku,
                game_id,
                f"https://{store_id}.example/{sku}",
                raw_title,
                platform,
                condition,
                run1_at,
                run2_at,
            ),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def add_pp(lid: int, run_id: int, ts: str, price: float, in_stock: int) -> None:
        conn.execute(
            "INSERT INTO price_point "
            "(listing_id, run_id, captured_at, native_currency, native_price, inr_price, in_stock) "
            "VALUES (?, ?, ?, 'INR', ?, ?, ?)",
            (lid, run_id, ts, price, price, in_stock),
        )

    # 1. Pre-Owned Only + OOP + Buy Soon: Astral Chain
    g_po = add_game("astral chain", "SWITCH", "2019-08-30", "Nintendo")
    l_po_used = add_listing("gameloot", "ac-used", g_po, "Astral Chain (Pre-Owned)", condition="PRE_OWNED")
    l_po_oos = add_listing("nistore", "ac-new", g_po, "Astral Chain", condition="NEW")
    add_pp(l_po_used, 1, run1_at, 3200.0, 1)
    add_pp(l_po_used, 2, run2_at, 3499.0, 1)
    add_pp(l_po_oos, 1, run1_at, 4199.0, 0)
    add_pp(l_po_oos, 2, run2_at, 4199.0, 0)

    # 2. Vanishing + OOP + Buy Soon + Price Premium + Cheaper Import: Xenoblade Chronicles 2
    g_van = add_game("xenoblade chronicles 2", "SWITCH", "2017-12-01", "Nintendo")
    l_van_ni = add_listing("nistore", "xb2-ni", g_van, "Xenoblade Chronicles 2")
    l_van_gl = add_listing("gameloot", "xb2-gl", g_van, "Xenoblade Chronicles 2")
    l_van_pa = add_listing("playasia", "xb2-pa", g_van, "Xenoblade Chronicles 2")
    add_pp(l_van_ni, 1, run1_at, 4000.0, 1)
    add_pp(l_van_ni, 2, run2_at, 6500.0, 1)
    add_pp(l_van_gl, 1, run1_at, 4200.0, 1)
    add_pp(l_van_gl, 2, run2_at, 4200.0, 0)
    add_pp(l_van_pa, 2, run2_at, 3800.0, 1)

    # 3. Restocked: Metroid Dread (1 store in run 1 -> 3 stores in run 2)
    g_rest = add_game("metroid dread", "SWITCH", "2021-10-08", "Nintendo")
    l_r1 = add_listing("gameloot", "md-1", g_rest, "Metroid Dread")
    l_r2 = add_listing("nistore", "md-2", g_rest, "Metroid Dread")
    l_r3 = add_listing("nekavo", "md-3", g_rest, "Metroid Dread")
    add_pp(l_r1, 1, run1_at, 4299.0, 1)
    add_pp(l_r1, 2, run2_at, 4299.0, 1)
    add_pp(l_r2, 1, run1_at, 4399.0, 0)
    add_pp(l_r2, 2, run2_at, 4399.0, 1)
    add_pp(l_r3, 1, run1_at, 4499.0, 0)
    add_pp(l_r3, 2, run2_at, 4499.0, 1)

    # 4. Recently Gone + Import fallback: Bayonetta 2
    g_gone = add_game("bayonetta 2", "SWITCH", "2018-02-16", "Nintendo")
    l_g_in = add_listing("gameloot", "b2-in", g_gone, "Bayonetta 2")
    l_g_pa = add_listing("playasia", "b2-pa", g_gone, "Bayonetta 2")
    add_pp(l_g_in, 1, run1_at, 3999.0, 1)
    add_pp(l_g_in, 2, run2_at, 3999.0, 0)
    add_pp(l_g_pa, 2, run2_at, 4000.0, 1)

    # 5. Low Supply (SW2) + Buy Soon: Mario Kart World
    g_sw2 = add_game("mario kart world", "SWITCH2", "2025-06-05", "Nintendo")
    l_sw2 = add_listing("nistore", "mkw-1", g_sw2, "Mario Kart World", platform="SWITCH2")
    add_pp(l_sw2, 1, run1_at, 5499.0, 1)
    add_pp(l_sw2, 2, run2_at, 5499.0, 1)

    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def rarity_cloud_live_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    deps.reset()

    db_path = _seed_rarity_fixture_db(tmp_path)
    conn = db.connect(db_path)
    sock: socket.socket | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    try:

        def forbid_spawn(command: list[str]) -> int:
            raise AssertionError(f"Browser smoke test must never spawn a worker: {command}")

        launcher = RunLauncher(conn, PidLock(tmp_path / "run.lock"), spawn=forbid_spawn, db_lock=deps.db_lock)

        sock, port = _bind_ephemeral_socket()
        monkeypatch.setenv("TRACKER_MODE", "cloud")
        monkeypatch.setenv("TRACKER_PUBLIC_HOST", f"127.0.0.1:{port}")
        monkeypatch.setenv("TRACKER_ADMIN_TOKEN", "0123456789abcdefghijklmnopqrstuvwxyzABCD")

        app = create_app(port)
        app.dependency_overrides[deps.get_conn] = lambda: conn
        app.dependency_overrides[deps.get_launcher] = lambda: launcher

        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            if not thread.is_alive():
                raise RuntimeError("uvicorn test server exited before starting")
            time.sleep(0.05)
        assert server.started, "uvicorn test server did not start within 10s"

        yield f"http://127.0.0.1:{port}"
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5)
        if sock is not None:
            sock.close()
        conn.close()
        deps.reset()
        paths.data_dir.cache_clear()


def test_rarity_radar_page(rarity_cloud_live_server: str, chromium_browser: Browser) -> None:
    # Desktop (1280px) full flow: nav / -> /rarity -> /, tabs, search, sort, drawer, watch, theme.
    desktop_ctx = chromium_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = desktop_ctx.new_page()
        audit = _NetworkAudit(rarity_cloud_live_server)
        audit.attach(page)

        page.goto(rarity_cloud_live_server, wait_until="networkidle")
        expect(page.locator('header.topbar nav.primary-nav a[href="/rarity"]')).to_be_visible()
        expect(page.locator('#quickPills a.nav-pill[href="/rarity"]')).to_be_visible()
        _assert_no_horizontal_overflow(page)

        # Navigate from Deals to Rarity Radar via topbar nav.
        page.locator('header.topbar nav.primary-nav a[href="/rarity"]').click()
        page.wait_for_load_state("networkidle")
        expect(page).to_have_url(re.compile(r"/rarity$"))
        expect(page.locator("#rarityHeading")).to_have_text("Rarity Radar")
        expect(page.locator('header.topbar nav.primary-nav a[aria-current="page"]')).to_have_text(
            "Rarity Radar"
        )

        # All tabs render with live counts and default Buy Soon shows active NEW vanishing games.
        expect(page.locator('#rarityTabs .tab-count[data-count="buy_soon"]')).to_have_text("1")
        expect(page.locator('#rarityTabs .tab-count[data-count="pre_owned"]')).to_have_text("1")
        expect(page.locator('#rarityTabs .tab-count[data-count="oop"]')).to_have_text("2")
        expect(page.locator('#rarityTabs .tab-count[data-count="restocked"]')).to_have_text("1")
        expect(page.locator('#rarityTabs .tab-count[data-count="gone"]')).to_have_text("1")
        expect(page.locator('#rarityTabs .tab-count[data-count="low_supply"]')).to_have_text("1")

        cards = page.locator("#rarityGrid .rarity-card")
        expect(cards).to_have_count(1)
        expect(page.locator("#rarityGrid .price-warn")).to_contain_text("above tracked low")
        expect(page.locator("#rarityGrid .import-tip")).to_contain_text("Cheaper to import")
        _assert_no_horizontal_overflow(page)

        # Switching tabs updates cards cleanly.
        page.locator('#rarityTabs button[data-tab="pre_owned"]').click()
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text("Astral Chain")

        page.locator('#rarityTabs button[data-tab="gone"]').click()
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text("Bayonetta 2")
        expect(cards.first).to_contain_text("Sold out in India")
        expect(cards.first).to_contain_text("Import fallback")

        page.locator('#rarityTabs button[data-tab="low_supply"]').click()
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text("Mario Kart World")

        page.locator('#rarityTabs button[data-tab="oop"]').click()
        expect(cards).to_have_count(2)

        # Search narrows cards and clearing restores them.
        page.locator("#rarityQ").fill("xenoblade")
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text("Xenoblade Chronicles 2")
        page.locator("#rarityQ").fill("")
        expect(cards).to_have_count(2)

        # Sort reorders cards cleanly.
        page.locator("#raritySort").select_option("title:asc")
        expect(cards.first.locator(".game-card-title")).to_contain_text("Astral Chain")
        page.locator("#raritySort").select_option("price:desc")
        expect(cards.first.locator(".game-card-title")).to_contain_text("Xenoblade Chronicles 2")

        # Clicking a card opens #gameDrawer with SVG chart + store offers.
        cards.first.locator("button.open-drawer").click()
        dialog = page.locator("dialog#gameDrawer")
        expect(dialog).to_be_visible()
        expect(page.locator("#drawerChart svg.history-svg")).to_be_visible()
        expect(page.locator("#drawerOffers table.drawer-offers tbody tr")).to_have_count(3)
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()

        # 1-click Watch toggles cleanly in browser-local watchlist.
        watch_btn = cards.first.locator("button.watch")
        expect(watch_btn).to_contain_text("☆ Watch")
        watch_btn.click()
        expect(watch_btn).to_contain_text("★ Watching")
        stored = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert len(stored) == 1
        watch_btn.click()
        expect(watch_btn).to_contain_text("☆ Watch")
        stored_after = page.evaluate(
            "() => JSON.parse(localStorage.getItem('switch-tracker:watchlist:v1') || '[]')"
        )
        assert stored_after == []

        # Theme toggle switches to light, persists back to Deals (/), then returns to dark.
        theme_btn = page.locator("#themeToggle")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
        theme_btn.click()
        assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
        _assert_no_horizontal_overflow(page)

        page.locator('header.topbar nav.primary-nav a[href="/"]').click()
        page.wait_for_load_state("networkidle")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
        page.locator("#themeToggle").click()
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        assert "/static/js/rarity.js" in audit.js_modules
        assert "/api/rarity" in audit.requested_paths
        assert "/api/watchlist" not in audit.requested_paths
        _assert_no_horizontal_overflow(page)
        audit.assert_clean(require_main=False)
    finally:
        desktop_ctx.close()

    # Mobile (390px) verification: zero overflow, tabs, drawer, and theme toggle.
    mobile_ctx = chromium_browser.new_context(viewport={"width": 390, "height": 844})
    try:
        page = mobile_ctx.new_page()
        audit = _NetworkAudit(rarity_cloud_live_server)
        audit.attach(page)

        page.goto(f"{rarity_cloud_live_server}/rarity", wait_until="networkidle")
        expect(page.locator("#rarityGrid .rarity-card")).to_have_count(1)
        _assert_no_horizontal_overflow(page)

        page.locator('#rarityTabs button[data-tab="restocked"]').click()
        expect(page.locator("#rarityGrid .rarity-card")).to_have_count(1)
        expect(page.locator("#rarityGrid .rarity-card").first).to_contain_text("Metroid Dread")
        _assert_no_horizontal_overflow(page)

        page.locator("#rarityGrid .rarity-card button.open-drawer").first.click()
        expect(page.locator("dialog#gameDrawer")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("dialog#gameDrawer")).to_be_hidden()

        assert "/static/js/rarity.js" in audit.js_modules
        assert "/api/rarity" in audit.requested_paths
        _assert_no_horizontal_overflow(page)
        audit.assert_clean(require_main=False)
    finally:
        mobile_ctx.close()


def test_best_deals_watchlist_sort_new_badge_and_chart_filter(
    cloud_live_server: str, chromium_browser: Browser
) -> None:
    """Verify Best deals store auto-switch, Watchlist sort & New badge, and Drawer chart store filter."""
    context = chromium_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        audit = _NetworkAudit(cloud_live_server)
        audit.attach(page)

        page.goto(cloud_live_server, wait_until="networkidle")

        # 1. Selecting a store auto-switches Games sort from Most stores -> Best deals,
        # and Play-Asia rows display both sticker price and landed import price (+31% customs).
        sort_select = page.locator("#mobileSort")
        expect(sort_select).to_have_value("offers:desc")
        page.locator("#storeGroup > summary").click()
        page.locator('#storeBoxes input[value="playasia"]').check()
        expect(sort_select).to_have_value("deal:desc")
        assert "sort=deal" in page.url
        expect(page.locator("#list .landed").first).to_contain_text("incl. 31% customs")

        # 1b. Interactive Import Price Calculator dialog calculates live landed cost.
        page.locator("#openImportCalc").click()
        calc_dialog = page.locator("dialog#importCalcDialog")
        expect(calc_dialog).to_be_visible()
        page.locator("#calcCurrency").select_option("INR")
        page.locator("#calcPrice").fill("4000")
        expect(page.locator("#calcResult .calc-total")).to_contain_text("₹5,239")
        page.keyboard.press("Escape")
        expect(calc_dialog).to_be_hidden()

        # Reload preserves ?sort=deal&dir=desc.
        page.reload(wait_until="networkidle")
        expect(sort_select).to_have_value("deal:desc")

        # Reset filters before testing watchlist & chart.
        page.locator("#reset").click()
        expect(sort_select).to_have_value("offers:desc")

        # 2. Watchlist sorting + New badge in Deals / At target.
        # Seed baseline seen-deals as empty so a newly added at-target watch is marked "New".
        page.evaluate("() => localStorage.setItem('switch-tracker:watch-seen-deals:v1', '[]')")
        # Star Zelda and Hades via the table watch buttons.
        page.locator('#list button.watch[data-game*="zelda"]').first.click()
        page.locator('#list button.watch[data-game*="hades"]').first.click()
        expect(page.locator("#watch tbody tr")).to_have_count(2)

        # Sort watchlist by price asc / desc and title asc.
        watch_sort = page.locator("#watchSort")
        expect(watch_sort).to_be_visible()
        watch_sort.select_option("price:asc")
        expect(page.locator("#watch tbody tr .watch-title").first).to_contain_text("Hades")
        watch_sort.select_option("price:desc")
        expect(page.locator("#watch tbody tr .watch-title").first).to_contain_text("Zelda")
        watch_sort.select_option("title:asc")
        expect(page.locator("#watch tbody tr .watch-title").first).to_contain_text("Hades")

        # Set target on Zelda above its current price so it hits target and gets marked "New".
        zelda_target = page.locator('#watch input.target[data-game*="zelda"]')
        zelda_target.fill("6000")
        zelda_target.blur()
        expect(page.locator("#watch .tag.new-deal")).to_have_count(1)
        expect(page.locator('#watchFilter button[data-wfilter="deals"]')).to_contain_text("1 new")
        page.locator("#watchMarkSeen").click()
        expect(page.locator("#watch .tag.new-deal")).to_have_count(0)

        # 3. Price history chart per-store filter in #gameDrawer.
        page.locator('#watch button.show-game[data-game*="zelda"]').click()
        dialog = page.locator("dialog#gameDrawer")
        expect(dialog).to_be_visible()
        expect(page.locator("#drawerChart svg.history-svg")).to_be_visible()
        legend_btns = page.locator("#drawerChart button.chart-legend-btn")
        assert legend_btns.count() >= 2
        all_btn = page.locator("#drawerChart button[data-chart-all]")
        expect(all_btn).to_have_attribute("aria-pressed", "true")

        # Click first store to isolate it.
        legend_btns.first.click()
        expect(all_btn).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#drawerChart button.chart-legend-btn[aria-pressed='true']")).to_have_count(1)
        expect(page.locator("#drawerChart .chart-summary")).to_contain_text("1 store")

        # Click All stores to restore full comparison.
        all_btn.click()
        expect(all_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#drawerChart .chart-summary")).to_contain_text("stores")

        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        _assert_no_horizontal_overflow(page)
        audit.assert_clean()
    finally:
        context.close()
