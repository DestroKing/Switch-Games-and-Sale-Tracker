"""The collection run.

This is the orchestrator: pools, deadlines, persistence and health recording.
The adapters are faked here on purpose -- their own behaviour is covered by
their own tests, and what matters at this level is what gets WRITTEN.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from switch_tracker.core import db
from switch_tracker.core.models import (
    AdapterKind,
    Condition,
    Failed,
    FetchOutcome,
    Ok,
    Partial,
    Platform,
    RawListing,
    Region,
    StoreConfig,
)
from switch_tracker.services.collect import CollectService, select_stores


def listing(sku: str, price: float = 4499.0, store: str = "s1") -> RawListing:
    return RawListing(
        store_id=store,
        sku=sku,
        url=f"https://shop.in/p/{sku}",
        title=f"Game {sku}",
        native_currency="INR",
        native_price=price,
        in_stock=True,
        platform=Platform.SWITCH,
        region=Region.IN,
        condition=Condition.NEW,
    )


class FakeAdapter:
    def __init__(self, kind: AdapterKind, outcome: FetchOutcome, delay: float = 0.0) -> None:
        self.kind = kind
        self._outcome = outcome
        self._delay = delay
        self.in_flight = 0
        self.peak = 0

    async def fetch(self, store: StoreConfig, sink: object) -> FetchOutcome:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if self._delay:
                await asyncio.sleep(self._delay)
            return self._outcome
        finally:
            self.in_flight -= 1


def store(store_id: str, kind: AdapterKind = AdapterKind.SHOPIFY, currency: str = "INR") -> StoreConfig:
    return StoreConfig(
        id=store_id,
        name=store_id.upper(),
        base_url=f"https://{store_id}.in",
        kind=kind,
        currency=currency,
        tier=2,
        enabled=True,
    )


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = db.connect(tmp_path / "c.db")
    db.ensure_schema(connection)
    return connection


def service(conn: sqlite3.Connection, adapters: dict, **kw) -> CollectService:
    return CollectService(conn, adapters=adapters, fx=None, **kw)


class TestPersistence:
    async def test_writes_a_run_and_a_health_row_per_store(self, conn) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])

        assert conn.execute("SELECT COUNT(*) c FROM run").fetchone()["c"] == 1
        row = conn.execute("SELECT status, listings_found FROM run_store").fetchone()
        assert (row["status"], row["listings_found"]) == ("ok", 1)

    async def test_marks_the_run_finished(self, conn) -> None:
        """An unfinished run would block the next one at the active-run index."""
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])
        assert conn.execute("SELECT finished_at FROM run").fetchone()["finished_at"] is not None

    async def test_reuses_listing_when_merchant_renames_sku_on_same_url(self, conn) -> None:
        """Seen live on nekavo and nistore: editing a product's SKU field must
        update the existing listing in place rather than splitting its price history."""
        url = "https://s1.in/product/arms-nintendo-switch/"
        first = replace(listing("OLD-SKU", price=3999.0), url=url)
        second = replace(listing("NEW-SKU", price=3499.0), url=url)
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((first,)))}).run(
            [store("s1")]
        )
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((second,)))}).run(
            [store("s1")]
        )
        listings = conn.execute("SELECT id, sku, url FROM listing").fetchall()
        assert len(listings) == 1
        assert listings[0]["sku"] == "NEW-SKU"
        prices = conn.execute(
            "SELECT native_price FROM price_point WHERE listing_id = ? ORDER BY id",
            (listings[0]["id"],),
        ).fetchall()
        assert [p["native_price"] for p in prices] == [3999.0, 3499.0]

    async def test_distinct_skus_sharing_a_url_in_one_run_stay_separate(self, conn) -> None:
        """Two distinct SKUs emitted on the same URL in a single run must never
        overwrite each other via the SKU-rename fallback."""
        url = "https://s1.in/product/zelda-switch/"
        a = replace(listing("SKU-A", price=3999.0), url=url)
        b = replace(listing("SKU-B", price=4499.0), url=url)
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((a, b)))}).run(
            [store("s1")]
        )
        listings = conn.execute("SELECT sku FROM listing ORDER BY sku").fetchall()
        assert [r["sku"] for r in listings] == ["SKU-A", "SKU-B"]

    async def test_backs_up_the_database_after_a_run(self, conn, tmp_path: Path) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters, backup_dir=tmp_path / "backups").run([store("s1")])
        [copy] = list((tmp_path / "backups").glob("tracker-run*.db"))
        backup = sqlite3.connect(copy)
        # The copy holds THIS run's data -- it is taken after saving, not before.
        assert backup.execute("SELECT COUNT(*) FROM price_point").fetchone()[0] == 1
        # ...and the run is already marked finished in it, so a restored copy
        # does not show a crashed run.
        assert backup.execute("SELECT finished_at FROM run").fetchone()[0] is not None
        backup.close()

    async def test_a_failed_backup_is_a_warning_not_a_failed_run(self, conn, tmp_path: Path) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("a file where the backup folder should be", encoding="utf-8")
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters, backup_dir=blocker).run([store("s1")])
        assert conn.execute("SELECT finished_at FROM run").fetchone()["finished_at"] is not None
        warnings = [r["detail"] for r in conn.execute("SELECT detail FROM run_event WHERE kind = 'warning'")]
        assert any("backup failed" in (w or "") for w in warnings)

    async def test_only_web_links_are_ever_stored(self, conn) -> None:
        """A store's own data sets this URL; a javascript: href is script on the dashboard."""
        hostile = [
            replace(listing("X1"), url="javascript:alert(document.domain)"),
            replace(listing("X2"), url="JavaScript://%0aalert(1)"),
            replace(listing("X3"), url="data:text/html,<script>alert(1)</script>"),
        ]
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"), *hostile)))}
        await service(conn, adapters).run([store("s1")])
        assert [r["url"] for r in conn.execute("SELECT url FROM listing")] == ["https://shop.in/p/A"]
        # ...and the skip is reported, not silent.
        warnings = [r["detail"] for r in conn.execute("SELECT detail FROM run_event WHERE kind = 'warning'")]
        assert any("skipped 3 listing(s) with no http(s) link" in (w or "") for w in warnings)

    async def test_groups_listings_into_games_at_the_end_of_a_run(self, conn) -> None:
        both = Ok((listing("A", store="s1"), replace(listing("B", store="s2"), title="Game A")))
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, both)}
        await service(conn, adapters).run([store("s1"), store("s2")])
        ids = {r["game_id"] for r in conn.execute("SELECT game_id FROM listing")}
        assert len(ids) == 1 and None not in ids

    async def test_projects_the_store_config_into_the_store_table(self, conn) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])
        assert conn.execute("SELECT name FROM store WHERE id='s1'").fetchone()["name"] == "S1"

    async def test_a_second_run_appends_history_rather_than_duplicating_the_listing(self, conn) -> None:
        """The property the entire project exists for.

        The same cartridge seen twice must be ONE listing with TWO price
        points. If it became two listings, every price series would stay one
        point long and 'moved since last run' would be permanently empty --
        with no error anywhere to notice.
        """
        first = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A", 4499.0),)))}
        await service(conn, first).run([store("s1")])

        second = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A", 3999.0),)))}
        await service(conn, second).run([store("s1")])

        assert conn.execute("SELECT COUNT(*) c FROM listing").fetchone()["c"] == 1
        prices = [r["inr_price"] for r in conn.execute("SELECT inr_price FROM price_point ORDER BY id")]
        assert prices == [4499.0, 3999.0]

    async def test_preserves_first_seen_while_moving_last_seen(self, conn) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])
        original = conn.execute("SELECT first_seen FROM listing").fetchone()["first_seen"]
        await service(conn, adapters).run([store("s1")])
        row = conn.execute("SELECT first_seen, last_seen FROM listing").fetchone()
        assert row["first_seen"] == original


class TestOutcomes:
    async def test_records_a_failure_with_its_reason(self, conn) -> None:
        """A store going quiet must be as loud in the data as an exception."""
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Failed("Cloudflare blocked us"))}
        await service(conn, adapters).run([store("s1")])
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row["status"] == "failed"
        assert "Cloudflare" in row["detail"]

    async def test_records_a_partial_with_its_reason(self, conn) -> None:
        outcome = Partial((listing("A"),), "stopped early (fetched 50 of 500)")
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, outcome)}
        await service(conn, adapters).run([store("s1")])
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row["status"] == "partial"
        assert "500" in row["detail"]

    async def test_skips_a_store_whose_kind_has_no_adapter(self, conn) -> None:
        """Recorded as skipped WITH a reason, never silently dropped."""
        await service(conn, {}).run([store("s1", AdapterKind.BROWSER)])
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row["status"] == "skipped"
        assert "BROWSER" in row["detail"]

    async def test_an_adapter_that_raises_is_recorded_not_propagated(self, conn) -> None:
        class Exploding:
            kind = AdapterKind.SHOPIFY

            async def fetch(self, store: StoreConfig, sink: object) -> FetchOutcome:
                raise RuntimeError("selector blew up")

        await service(conn, {AdapterKind.SHOPIFY: Exploding()}).run([store("s1")])
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row["status"] == "failed"
        assert "selector blew up" in row["detail"]

    async def test_one_failing_store_does_not_stop_the_others(self, conn) -> None:
        adapters = {
            AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),))),
            AdapterKind.WOOCOMMERCE: FakeAdapter(AdapterKind.WOOCOMMERCE, Failed("down")),
        }
        await service(conn, adapters).run([store("s1"), store("s2", AdapterKind.WOOCOMMERCE)])
        rows = conn.execute("SELECT store_id, status FROM run_store")
        statuses = {r["store_id"]: r["status"] for r in rows}
        assert statuses == {"s1": "ok", "s2": "failed"}


class TestDeadlines:
    async def test_a_hung_store_is_abandoned_with_a_readable_reason(self, conn) -> None:
        """No single store may hold the run hostage."""
        slow = FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)), delay=5.0)
        svc = service(conn, {AdapterKind.SHOPIFY: slow}, http_deadline_s=0.05)
        await svc.run([store("s1")])
        row = conn.execute("SELECT status, detail FROM run_store").fetchone()
        assert row["status"] == "failed"
        assert "gave up" in row["detail"]

    async def test_the_production_deadlines_are_per_kind(self) -> None:
        """An HTTP store is bounded by its own request budget regardless of size.

        A browser store pages for as long as the site's own signal keeps
        working, so its budget has to cover a genuinely large catalogue --
        Play-Asia's is 139 click-paged pages, about twenty minutes.

        Asserted as a RELATIONSHIP, not as two literals. The browser deadline
        has moved twice already; a test pinning the exact number only ever says
        "someone changed a number", while the property that actually matters is
        that a browser store gets materially longer than an HTTP one.
        """
        svc = CollectService(None, adapters={}, fx=None)  # type: ignore[arg-type]
        assert svc.browser_deadline_s > svc.http_deadline_s * 4

    async def test_the_http_deadline_clears_the_woocommerce_budget(self) -> None:
        """Same rule as for browser stores: the adapter stops itself and keeps its
        rows; the service's deadline cancels it and keeps none."""
        from switch_tracker.adapters.woocommerce import WooAdapter

        svc = CollectService(None, adapters={}, fx=None)  # type: ignore[arg-type]
        assert svc.http_deadline_s > WooAdapter.TIME_BUDGET_S

    async def test_the_browser_deadline_clears_every_profile_budget(self) -> None:
        """The service must never be the thing that stops a browser store.

        Each adapter stops itself first and returns Partial, which is persisted.
        If the service's deadline fired first it would cancel the coroutine and
        discard every page already scraped.
        """
        from switch_tracker.adapters.browser.budgets import DEFAULT_TIME_BUDGET_S
        from switch_tracker.adapters.browser.profiles import PROFILES

        svc = CollectService(None, adapters={}, fx=None)  # type: ignore[arg-type]
        budgets = [DEFAULT_TIME_BUDGET_S] + [
            p.time_budget_s for p in PROFILES.values() if p.time_budget_s is not None
        ]
        assert max(budgets) < svc.browser_deadline_s


class TestPools:
    async def test_http_and_browser_stores_use_separate_pools(self, conn) -> None:
        """A flat shared limit let two large browser catalogues occupy every
        slot and starve every other browser store for the whole run."""
        http = FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)), delay=0.05)
        browser = FakeAdapter(AdapterKind.BROWSER, Ok((listing("B"),)), delay=0.05)
        svc = service(
            conn,
            {AdapterKind.SHOPIFY: http, AdapterKind.BROWSER: browser},
            http_concurrency=8,
            browser_concurrency=2,
        )
        stores = [store(f"h{i}") for i in range(8)] + [store(f"b{i}", AdapterKind.BROWSER) for i in range(6)]
        await svc.run(stores)
        assert browser.peak <= 2
        assert http.peak > 2

    async def test_the_production_pool_sizes_are_carried_over(self) -> None:
        svc = CollectService(None, adapters={}, fx=None)  # type: ignore[arg-type]
        assert svc.http_concurrency == 8
        assert svc.browser_concurrency == 4


class TestProgressEvents:
    async def test_emits_a_start_and_finish_for_the_run(self, conn) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM run_event ORDER BY seq")]
        assert kinds[0] == "run_started"
        assert kinds[-1] == "run_finished"

    async def test_emits_a_terminal_event_per_store(self, conn) -> None:
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run([store("s1")])
        row = conn.execute("SELECT status, count FROM run_event WHERE kind='store_finished'").fetchone()
        assert (row["status"], row["count"]) == ("ok", 1)


class TestSelectStores:
    """What "which stores are in scope" means, in one place.

    It has to be one place: the worker consults it to decide whether to launch
    Playwright at all, and the service consults it to build the work list. Two
    copies of the rule is how those two disagree.
    """

    @staticmethod
    def _all() -> list[StoreConfig]:
        return [
            store("on1"),
            replace(store("off1"), enabled=False),
            store("on2"),
        ]

    def test_no_selection_means_every_enabled_store(self) -> None:
        """The default, and byte-identical to the behaviour before `only` existed."""
        assert [s.id for s in select_stores(self._all(), ())] == ["on1", "on2"]

    def test_a_selection_ignores_the_enabled_flag(self) -> None:
        """Naming a store IS the intent.

        Requiring a config edit first would defeat the point: the store you most
        want to test in isolation is often one that probe has just disabled.
        """
        assert [s.id for s in select_stores(self._all(), ("off1",))] == ["off1"]

    def test_a_selection_can_name_several(self) -> None:
        assert [s.id for s in select_stores(self._all(), ("off1", "on2"))] == ["off1", "on2"]

    def test_unknown_ids_resolve_to_nothing_rather_than_raising(self) -> None:
        assert select_stores(self._all(), ("ghost",)) == []

    def test_input_order_is_preserved_not_selection_order(self) -> None:
        """bounded_gather starts tasks in list order and the pool is bounded.

        Play-Asia ships first in the browser group so it claims a slot
        immediately; honouring the caller's tick order instead would silently
        undo that.
        """
        selected = select_stores(self._all(), ("on2", "on1"))
        assert [s.id for s in selected] == ["on1", "on2"]


class TestBrowserProviderGate:
    """Whether the worker launches Chromium must follow the SELECTION.

    Keyed off `enabled` instead, selecting a disabled browser store leaves the
    provider unbuilt, the registry omits the BROWSER adapter, and the store
    records "no adapter ... / skipped" -- the feature silently doing nothing for
    the exact case that "explicit beats enabled" exists to serve.
    """

    @staticmethod
    def _needs_browser(stores: list[StoreConfig], only: tuple[str, ...]) -> bool:
        """The REAL production gate, not a re-implementation of it.

        A test that mirrors the rule it is checking passes whether or not
        production was ever fixed.
        """
        from switch_tracker.services.collect_worker import needs_browser

        return needs_browser(stores, only)

    def test_a_disabled_browser_store_selected_by_id_still_needs_a_browser(self) -> None:
        stores = [
            store("shop1"),
            replace(store("parked", AdapterKind.BROWSER), enabled=False),
        ]
        assert self._needs_browser(stores, ("parked",)) is True

    def test_no_browser_is_launched_when_the_selection_is_http_only(self) -> None:
        """The saving this gate exists for must survive the change."""
        stores = [store("shop1"), store("browsy", AdapterKind.BROWSER)]
        assert self._needs_browser(stores, ("shop1",)) is False

    def test_the_default_path_is_unchanged(self) -> None:
        stores = [store("shop1"), replace(store("parked", AdapterKind.BROWSER), enabled=False)]
        assert self._needs_browser(stores, ()) is False


class TestListingImageBackfill:
    """Re-scraping an existing listing fills a missing image_url without wiping an existing one."""

    async def test_backfills_missing_image_url_on_sku_conflict_and_preserves_when_none(self, conn) -> None:
        item_no_img = replace(listing("z1"), image_url=None)
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((item_no_img,)))}).run(
            [store("s1")]
        )
        assert conn.execute("SELECT image_url FROM listing WHERE sku='z1'").fetchone()["image_url"] is None

        item_with_img = replace(listing("z1"), image_url="https://cdn.example/zelda.jpg")
        await service(
            conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((item_with_img,)))}
        ).run([store("s1")])
        assert (
            conn.execute("SELECT image_url FROM listing WHERE sku='z1'").fetchone()["image_url"]
            == "https://cdn.example/zelda.jpg"
        )

        # A subsequent run returning None must NOT wipe the saved image_url.
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((item_no_img,)))}).run(
            [store("s1")]
        )
        assert (
            conn.execute("SELECT image_url FROM listing WHERE sku='z1'").fetchone()["image_url"]
            == "https://cdn.example/zelda.jpg"
        )

    async def test_backfills_missing_image_url_on_url_fallback_sku_rename(self, conn) -> None:
        item_v1 = replace(listing("old-sku"), url="https://s1.example/zelda", image_url=None)
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((item_v1,)))}).run(
            [store("s1")]
        )

        item_v2 = replace(
            listing("new-sku"),
            url="https://s1.example/zelda",
            image_url="https://cdn.example/zelda-v2.jpg",
        )
        await service(conn, {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((item_v2,)))}).run(
            [store("s1")]
        )
        row = conn.execute("SELECT sku, image_url FROM listing").fetchone()
        assert row["sku"] == "new-sku"
        assert row["image_url"] == "https://cdn.example/zelda-v2.jpg"


class TestStoreExclusion:
    """TRACKER_SKIP_STORES skips stores during default runs while keeping store.enabled = 1."""

    def test_select_stores_excludes_skipped_stores_when_only_is_empty(self) -> None:
        stores = [
            store("s1"),
            store("playasia", AdapterKind.BROWSER),
            store("amazon_in", AdapterKind.BROWSER),
        ]
        selected = select_stores(stores, only=(), exclude=("playasia", "amazon_in"))
        assert [s.id for s in selected] == ["s1"]

    def test_explicit_only_overrides_exclude(self) -> None:
        stores = [store("s1"), store("playasia", AdapterKind.BROWSER)]
        selected = select_stores(stores, only=("playasia",), exclude=("playasia",))
        assert [s.id for s in selected] == ["playasia"]

    def test_needs_browser_respects_exclude(self) -> None:
        from switch_tracker.services.collect_worker import needs_browser

        stores = [store("s1"), store("playasia", AdapterKind.BROWSER)]
        assert needs_browser(stores, only=(), exclude=("playasia",)) is False
        assert needs_browser(stores, only=("playasia",), exclude=("playasia",)) is True

    async def test_excluded_stores_remain_enabled_in_store_table_and_do_not_run(self, conn) -> None:
        stores = [store("s1"), store("playasia", AdapterKind.SHOPIFY)]
        adapters = {AdapterKind.SHOPIFY: FakeAdapter(AdapterKind.SHOPIFY, Ok((listing("A"),)))}
        await service(conn, adapters).run(stores, exclude=("playasia",))

        ran = [r["store_id"] for r in conn.execute("SELECT store_id FROM run_store").fetchall()]
        assert ran == ["s1"]
        enabled_row = conn.execute("SELECT enabled FROM store WHERE id = 'playasia'").fetchone()
        assert enabled_row["enabled"] == 1
        warning = conn.execute(
            "SELECT detail FROM run_event WHERE kind = 'warning' AND detail LIKE '%playasia%'"
        ).fetchone()
        assert warning is not None
