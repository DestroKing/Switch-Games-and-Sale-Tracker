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

    def assert_clean(self) -> None:
        assert self.console_errors == [], f"Console errors: {self.console_errors}"
        assert self.page_errors == [], f"Uncaught page errors: {self.page_errors}"
        assert self.bad_responses == [], f"Local HTTP >= 400 responses: {self.bad_responses}"
        assert "/static/js/main.js" in self.js_modules
        assert len(self.js_modules) >= 10, f"Expected all ES modules loaded, got: {sorted(self.js_modules)}"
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

        # In desktop Grid view, the sort dropdown appears and re-orders cards cleanly.
        sort_select = page.locator("#mobileSort")
        expect(sort_select).to_be_hidden()
        page.locator('#layout button[data-v="grid"]').click()
        expect(sort_select).to_be_visible()
        first_card = page.locator("#list .games-grid .game-card-title").first
        expect(first_card).to_contain_text("Zelda")
        sort_select.select_option("price:asc")
        expect(first_card).to_contain_text("Hades")
        sort_select.select_option("price:desc")
        expect(first_card).to_contain_text("Xenoblade")
        page.locator('#layout button[data-v="table"]').click()
        expect(sort_select).to_be_hidden()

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
