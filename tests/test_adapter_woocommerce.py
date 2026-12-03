"""The WooCommerce Store API: public, unauthenticated, and the only adapter
with an authoritative "did we get everything" signal."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from switch_tracker.adapters.base import NullSink
from switch_tracker.adapters.woocommerce import WooAdapter
from switch_tracker.core.http import PoliteClient
from switch_tracker.core.models import (
    AdapterKind,
    Condition,
    Failed,
    Ok,
    Partial,
    Platform,
    Region,
    StoreConfig,
)

V1 = "/wp-json/wc/store/v1/products"
LEGACY = "/wp-json/wc/store/products"
TERMS = "/wp-json/wp/v2/product_cat"


def product(pid: int, name: str, minor: int = 449900, unit: int = 2, cats: list[str] | None = None):
    return {
        "id": pid,
        "name": name,
        "permalink": f"https://shop.in/product/{pid}",
        "is_in_stock": True,
        "categories": [{"name": c} for c in (cats or [])],
        "images": [{"src": f"https://cdn/{pid}.jpg"}],
        "prices": {"price": str(minor), "currency_code": "INR", "currency_minor_unit": unit},
    }


def page(*products, total: int | None = None):
    headers = {"content-type": "application/json"}
    if total is not None:
        headers["X-WP-Total"] = str(total)
    return (200, json.dumps(list(products)), headers)


@pytest.fixture
def adapter() -> WooAdapter:
    return WooAdapter(PoliteClient(min_gap_s=0.0, timeout_s=5.0, backoff_base_s=0.01))


def store_at(base: str, **kw) -> StoreConfig:
    base_cfg = StoreConfig(
        id="woo",
        name="Woo",
        base_url=base,
        kind=AdapterKind.WOOCOMMERCE,
        currency="INR",
        tier=2,
        enabled=True,
        platform_hint=Platform.SWITCH,
    )
    return replace(base_cfg, **kw)


class TestPathDiscovery:
    async def test_uses_the_v1_path_when_available(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, page(product(1, "Mario Kart World")))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)

    async def test_falls_back_to_the_legacy_path_for_older_installs(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, (404, "not here", {}))
        recorder.plan(LEGACY, page(product(1, "Mario Kart World")))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        assert any(h.startswith(LEGACY) for h in recorder.hits)

    async def test_html_encoded_names_are_decoded(self, adapter, server) -> None:
        """Seen live: the Store API sends "&#8211;" for a dash. Stored raw, it shows as
        literal text and the matcher reads "8211" as a word, splitting the game."""
        base, recorder = server
        recorder.plan(
            V1,
            page(product(1, "Batman: Arkham Trilogy &#8211; Nintendo Switch", cats=["Pre-Owned &amp; Used"])),
        )
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        [item] = result.listings
        assert item.title == "Batman: Arkham Trilogy \u2013 Nintendo Switch"
        assert item.condition == "PRE_OWNED"  # read from the decoded category name

    async def test_fails_readably_when_neither_path_answers(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, (404, "no", {}))
        recorder.plan(LEGACY, (404, "no", {}))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Failed)
        assert "Store API" in result.reason


class TestCategoryResolution:
    async def test_hgworld_uses_search_queries_without_category(self, adapter, server) -> None:
        """Cloudflare 403s this host's ``category=`` by every available route,
        while ``?search=switch`` answers 200 (~5 pages instead of 19 unscoped
        pages that timed out). Re-adding ``collections`` here silently returns
        zero listings; keeping ``platform_hint=None`` ensures search-matched
        accessories/consoles are still filtered out by the classifier.
        """
        from switch_tracker.config.stores import STORES

        base, recorder = server
        store = replace(next(s for s in STORES if s.id == "hgworld"), base_url=base)
        assert store.collections == ()
        assert store.search_queries == ("switch",)
        assert store.platform_hint is None
        recorder.plan(V1, page(product(1, "Zelda Nintendo Switch")))
        result = await adapter.fetch(store, NullSink())
        assert isinstance(result, Ok)
        assert not any("category=" in hit for hit in recorder.hits)
        assert any("search=switch" in hit for hit in recorder.hits)

    async def test_search_queries_deduplicates_products_across_terms(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(
            V1,
            page(product(1, "Zelda Nintendo Switch"), total=1),
            page(product(1, "Zelda Nintendo Switch"), product(2, "Mario Kart World Switch 2"), total=2),
        )
        result = await adapter.fetch(
            store_at(base, search_queries=("switch", "switch 2"), platform_hint=None),
            NullSink(),
        )
        assert isinstance(result, Ok)
        assert {item.sku for item in result.listings} == {"1", "2"}
        assert any("search=switch" in hit for hit in recorder.hits)
        assert any("search=switch%202" in hit for hit in recorder.hits)

    async def test_resolves_a_slug_to_its_numeric_term_id(self, adapter, server) -> None:
        """Filtering by raw slug silently returns zero on some installs.

        One real store had the term in product_cat with 213 products and
        ?category=<slug> still matched nothing. Resolving to the numeric id
        first is the version that works everywhere.
        """
        base, recorder = server
        recorder.plan(TERMS, (200, json.dumps([{"id": 42}]), {"content-type": "application/json"}))
        recorder.plan(V1, page(product(1, "Zelda")))
        await adapter.fetch(store_at(base, collections=("nintendo-games",)), NullSink())
        assert any("category=42" in h for h in recorder.hits)

    async def test_falls_back_to_the_raw_slug_when_the_lookup_is_empty(self, adapter, server) -> None:
        """product_cat is not exposed on every install."""
        base, recorder = server
        recorder.plan(TERMS, (200, "[]", {"content-type": "application/json"}))
        recorder.plan(V1, page(product(1, "Zelda")))
        await adapter.fetch(store_at(base, collections=("nintendo-games",)), NullSink())
        assert any("category=nintendo-games" in h for h in recorder.hits)


class TestPrices:
    async def test_divides_by_the_currency_minor_unit(self, adapter, server) -> None:
        """The Store API quotes minor units with the exponent per response.

        Getting this wrong yields prices 100x out.
        """
        base, recorder = server
        recorder.plan(V1, page(product(1, "Zelda", minor=449900, unit=2)))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].native_price == 4499.0

    async def test_honours_a_non_default_minor_unit(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, page(product(1, "Zelda", minor=4499, unit=0)))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].native_price == 4499.0

    async def test_takes_the_currency_from_the_response(self, adapter, server) -> None:
        base, recorder = server
        item = product(1, "Zelda")
        item["prices"]["currency_code"] = "USD"
        recorder.plan(V1, page(item))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].native_currency == "USD"


class TestClassificationContext:
    async def test_category_names_reach_the_condition_inference(self, adapter, server) -> None:
        """A store's own "Pre-Owned Games" category is the source of truth.

        This is why condition needs no per-store config.
        """
        base, recorder = server
        recorder.plan(V1, page(product(1, "Zelda", cats=["Pre-Owned Games"])))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].condition is Condition.PRE_OWNED


class TestCompleteness:
    async def test_x_wp_total_is_counted_once_per_query_not_once_per_page(self, adapter, server) -> None:
        """The bug this port fixes.

        Doing `expected_total += total` INSIDE the page loop (an earlier bug) made a
        213-item category spread over three pages accumulates 639 and reports
        "fetched 213 of 639 -- stopped early". A complete fetch was being
        labelled partial on every single run.
        """
        base, recorder = server
        first = [product(i, f"Game {i} Switch") for i in range(100)]
        second = [product(100 + i, f"Game {100 + i} Switch") for i in range(100)]
        third = [product(200 + i, f"Game {200 + i} Switch") for i in range(13)]
        recorder.plan_pages(V1, page(*first, total=213), page(*second, total=213), page(*third, total=213))

        result = await adapter.fetch(store_at(base), NullSink())

        assert isinstance(result, Ok), f"expected Ok, got {result}"
        assert len(result.listings) == 213

    async def test_reports_partial_on_a_genuine_shortfall(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, page(*(product(i, f"Game {i} Switch") for i in range(50)), total=500))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Partial)
        assert "500" in result.reason

    async def test_succeeds_when_the_store_sends_no_total(self, adapter, server) -> None:
        """Not every Woo version sends the header; its absence is not a fault."""
        base, recorder = server
        recorder.plan(V1, page(product(1, "Zelda")))
        assert isinstance(await adapter.fetch(store_at(base), NullSink()), Ok)


class TestFailures:
    async def test_product_http_failure_is_not_reported_as_empty_catalogue(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, page(product(1, "Zelda")), (403, "Forbidden", {}))
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Failed)
        assert "HTTP 403" in result.reason
        assert "no Switch products" not in result.reason

    async def test_later_http_failure_keeps_collected_products(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            V1,
            page(*(product(i, f"Game {i} Switch") for i in range(100))),
            (403, "Forbidden", {}),
        )
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Partial)
        assert len(result.listings) == 100
        assert "HTTP 403" in result.reason

    async def test_a_page_that_times_out_is_read_as_smaller_pages(self, adapter, server) -> None:
        """HG World, live: page 14 of 100 timed out on every retry and ended the walk.
        Page 2 of 100 is pages 5-8 of 25 -- the same products, four lighter requests."""
        base, recorder = server
        games = [product(i, f"Game {i} Switch") for i in range(230)]
        recorder.plan_pages(
            V1,
            page(*games[:100], total=230),
            (503, "busy", {}),  # page 2 of 100 fails on every retry
            page(*games[200:], total=230),  # page 3 of 100
            (200, "[]", {}),
            *(page(*games[100 + 25 * k : 125 + 25 * k], total=230) for k in range(4)),  # pages 5-8 of 25
        )
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Ok), result
        assert len(result.listings) == 230

    async def test_a_page_that_fails_even_split_is_skipped_not_the_end(self, adapter, server) -> None:
        base, recorder = server
        games = [product(i, f"Game {i} Switch") for i in range(230)]
        recorder.plan_pages(
            V1,
            page(*games[:100], total=230),
            (503, "busy", {}),
            page(*games[200:], total=230),
            *((503, "busy", {}) for _ in range(5)),  # pages 4-8: the split retry fails too
        )
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Partial)
        assert len(result.listings) == 130  # pages 1 and 3; only page 2's products are missing
        assert "page 2" in result.reason

    async def test_stops_itself_at_its_time_budget_and_keeps_what_it_read(self, adapter, server) -> None:
        """The service's deadline would cancel the store and keep nothing."""
        base, recorder = server
        games = [product(i, f"Game {i} Switch") for i in range(300)]
        recorder.plan_pages(V1, *(page(*games[100 * k : 100 * k + 100], total=300) for k in range(3)))
        adapter.TIME_BUDGET_S = 0.0  # spent before page 2 is asked for
        result = await adapter.fetch(store_at(base), NullSink())
        assert isinstance(result, Partial)
        assert len(result.listings) == 100
        assert "stopped after" in result.reason

    async def test_a_reachable_api_with_no_switch_products_is_a_failure(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(V1, page(product(1, "Canon EOS R5 Camera")))
        result = await adapter.fetch(store_at(base, platform_hint=None), NullSink())
        assert isinstance(result, Failed)

    async def test_uses_store_default_region_while_title_tags_override(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan(
            V1,
            page(
                product(1, "Mario Kart World - Switch"),
                product(2, "River City Girls (EU) - Switch"),
            ),
        )
        result = await adapter.fetch(store_at(base, default_region=Region.US), NullSink())
        assert isinstance(result, Ok)
        by_sku = {item.sku: item.region for item in result.listings}
        assert by_sku["1"] is Region.US
        assert by_sku["2"] is Region.EU
