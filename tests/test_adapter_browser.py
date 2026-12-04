"""The browser adapter end to end, against a real browser and a real server."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio

from switch_tracker import paths
from switch_tracker.adapters.base import NullSink
from switch_tracker.adapters.browser import adapter as adapter_module
from switch_tracker.adapters.browser.adapter import BrowserAdapter
from switch_tracker.adapters.browser.provider import BrowserProvider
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

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def provider() -> AsyncIterator[BrowserProvider]:
    instance = BrowserProvider()
    yield instance
    await instance.close()


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path))
    paths.data_dir.cache_clear()
    yield tmp_path
    paths.data_dir.cache_clear()


def card(name: str, price: str, href: str, extra: str = "") -> str:
    return (
        f'<div class="card"><h3 class="name">{name}</h3>'
        f'<span class="cost">{price}</span>{extra}'
        f'<a class="more" href="{href}">buy</a></div>'
    )


def shop_store(base: str, **kw) -> StoreConfig:
    cfg = StoreConfig(
        id="gamestheshop",
        name="Games The Shop",
        base_url=base,
        kind=AdapterKind.BROWSER,
        currency="INR",
        tier=1,
        enabled=True,
        platform_hint=Platform.SWITCH,
        search_urls=(f"{base}/shop?page={{p}}",),
    )
    return replace(cfg, **kw)


@pytest.fixture
def adapter(provider: BrowserProvider) -> BrowserAdapter:
    # gamestheshop's real profile targets div.ak-card; point it at the simple
    # markup these tests serve instead of duplicating a whole store profile.
    # Production settle delays are courtesy to real shops; a local test server
    # needs none of it, and paying it here would make the suite 5x slower for
    # no extra coverage.
    return BrowserAdapter(provider, profile_for=_test_profile, settle_ms=(0, 0), render_ms=0)


def _test_profile(store_id: str):  # type: ignore[no-untyped-def]
    from switch_tracker.adapters.browser.profiles import StoreProfile
    from switch_tracker.core.models import Region

    return StoreProfile(
        card=("div.card",),
        title=("h3.name",),
        price=("span.cost",),
        link=("a.more",),
        out_of_stock=(":has-text('Sold Out')",),
        default_region=Region.IN,
        platform_hint=Platform.SWITCH,
    )


class TestCollecting:
    async def test_collects_listings_from_a_rendered_page(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Mario Kart World', '₹4,499', '/p/1')}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert [listing.title for listing in result.listings] == ["Mario Kart World"]
        assert result.listings[0].native_price == 4499.0

    async def test_captures_card_image_url_on_listing(self, adapter, server) -> None:
        base, recorder = server
        img_card = card("Mario Kart World", "₹4,499", "/p/1", '<img data-lazy-src="/img/mkw.jpg">')
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{img_card}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].image_url == f"{base}/img/mkw.jpg"

    async def test_derives_a_stable_sku_and_an_absolute_url(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (
                200,
                f"<html><body>{card('Zelda TotK', '₹4,299', '/product/zelda-totk?ref=x')}</body></html>",
                {},
            ),
            (200, "<html><body></body></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].sku == "zelda-totk"
        assert result.listings[0].url.startswith("http")

    async def test_classifies_out_non_games(self, adapter, server) -> None:
        base, recorder = server
        body = card("Mario Kart World", "₹4,499", "/p/1") + card(
            "Nintendo Switch Pro Controller", "₹5,999", "/p/2"
        )
        recorder.plan_pages(
            "/shop", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert [listing.title for listing in result.listings] == ["Mario Kart World"]

    async def test_marks_an_out_of_stock_card(self, adapter, server) -> None:
        base, recorder = server
        body = card("Splatoon 3", "₹3,999", "/p/1", '<span class="b">Sold Out</span>')
        recorder.plan_pages(
            "/shop", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert result.listings[0].in_stock is False


class TestRegionDisambiguation:
    async def test_same_product_url_two_regions_are_kept_as_separate_listings(
        self, provider: BrowserProvider, server
    ) -> None:
        base, recorder = server
        body = card("Zelda (Asia English)", "Rs. 4499", "/p/zelda-shared") + card(
            "Zelda (Japan)", "Rs. 4299", "/p/zelda-shared"
        )
        recorder.plan_pages(
            "/shop", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )

        def region_profile(store_id: str):
            return replace(_test_profile(store_id), sku_includes_region=True)

        adapter = BrowserAdapter(provider, profile_for=region_profile, settle_ms=(0, 0), render_ms=0)
        result = await adapter.fetch(shop_store(base), NullSink())

        assert isinstance(result, Ok)
        assert len(result.listings) == 2
        assert {listing.region for listing in result.listings} == {Region.ASIA_EN, Region.JP}


class TestPagination:
    async def test_follows_the_url_template_across_pages(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Game One Switch', '₹1,999', '/p/1')}</body></html>", {}),
            (200, f"<html><body>{card('Game Two Switch', '₹2,999', '/p/2')}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert len(result.listings) == 2

    async def test_stops_on_a_genuinely_empty_page(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Only Game Switch', '₹1,999', '/p/1')}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        await adapter.fetch(shop_store(base), NullSink())
        pages = [h for h in recorder.hits if h.startswith("/shop")]
        assert len(pages) == 2

    async def test_dedupes_repeated_products_across_pages(self, adapter, server) -> None:
        """Sites recycle 'related items' filler into trailing pages."""
        base, recorder = server
        same = f"<html><body>{card('Repeated Game Switch', '₹1,999', '/p/same')}</body></html>"
        recorder.plan_pages("/shop", (200, same, {}), (200, same, {}), (200, "<html></html>", {}))
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Ok)
        assert len(result.listings) == 1

    async def test_reports_progress_per_page(self, adapter, server) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Game One Switch', '₹1,999', '/p/1')}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        seen: list[tuple[int, int]] = []

        class Spy:
            def page(self, store_id: str, page: int, count: int) -> None:
                seen.append((page, count))

        await adapter.fetch(shop_store(base), Spy())
        assert seen and seen[0] == (1, 1)


class TestFailures:
    async def test_a_page_with_nothing_extractable_fails_and_dumps_diagnostics(
        self, adapter, server, data_dir: Path
    ) -> None:
        """A silent zero is the worst failure mode a scraper has.

        The reason must be openable in a browser, not just a number.
        """
        base, recorder = server
        recorder.plan_pages("/shop", (200, "<html><body><p>nothing</p></body></html>", {}))
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Failed)
        assert "gamestheshop" in result.reason
        assert (data_dir / "diagnostics" / "gamestheshop.html").exists()

    async def test_a_store_with_no_search_urls_fails_readably(self, adapter, server) -> None:
        base, _ = server
        result = await adapter.fetch(shop_store(base, search_urls=()), NullSink())
        assert isinstance(result, Failed)
        assert "searchUrls" in result.reason or "search_urls" in result.reason


class TestCompleteness:
    async def test_flags_a_shortfall_against_the_stores_own_claim(self, adapter, server) -> None:
        """Best-effort only -- scraped prose, not a structured total."""
        base, recorder = server
        body = "<p>Showing 1-1 of 500 results</p>" + card("One Game Switch", "₹1,999", "/p/1")
        recorder.plan_pages(
            "/shop", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(shop_store(base), NullSink())
        assert isinstance(result, Partial)
        assert "500" in result.reason


class TestBrowserContext:
    async def test_emulates_an_indian_locale_and_timezone(self, provider) -> None:
        """Amazon and Play-Asia serve locale-dependent PRICES.

        Dropping this silently changes the data being recorded.
        """
        context = await provider.new_context()
        try:
            page = await context.new_page()
            await page.goto("about:blank")
            tz = await page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
            locale = await page.evaluate("navigator.language")
            assert tz in {"Asia/Kolkata", "Asia/Calcutta"}
            assert locale == "en-IN"
        finally:
            await context.close()

    async def test_hides_the_automation_flag(self, provider) -> None:
        context = await provider.new_context()
        try:
            page = await context.new_page()
            await page.goto("about:blank")
            assert await page.evaluate("navigator.webdriver") in (None, False)
        finally:
            await context.close()

    async def test_user_agent_matches_the_launched_browser_major_version(
        self, provider: BrowserProvider
    ) -> None:
        """A hardcoded stale Chrome UA disagrees with Sec-CH-UA and triggers Amazon 503s."""
        browser = await provider.browser()
        major = browser.version.split(".", 1)[0]
        context = await provider.new_context()
        try:
            page = await context.new_page()
            await page.goto("about:blank")
            ua = str(await page.evaluate("navigator.userAgent"))
            assert f"Chrome/{major}.0.0.0" in ua, ua
            assert "HeadlessChrome" not in ua, ua
        finally:
            await context.close()

    async def test_user_agent_builder_formats_platform_and_version(self) -> None:
        from switch_tracker.adapters.browser.provider import _user_agent_for

        assert "Windows NT 10.0; Win64; x64" in _user_agent_for("158.0.8127.88", "win32")
        assert "Chrome/158.0.0.0" in _user_agent_for("158.0.8127.88", "win32")
        assert "X11; Linux x86_64" in _user_agent_for("140.0.1.2", "linux")
        assert "Macintosh; Intel Mac OS X 10_15_7" in _user_agent_for("140.0.1.2", "darwin")
        assert "Chrome/128.0.0.0" in _user_agent_for("unknown", "win32")


class TestSessionCookies:
    """Play-Asia prices per session, so currency='INR' is a claim the adapter
    has to make true. These cookies were previously set only in a standalone
    scraping script, never by the collector -- so the shipped config asserted
    INR while the collector recorded whatever the default session quoted."""

    async def test_pins_session_cookies_before_the_first_navigation(
        self, provider: BrowserProvider, server
    ) -> None:
        base, recorder = server
        # The card's title is written from document.cookie, so the extracted
        # title proves the cookie was present when the page's scripts ran --
        # not merely that add_cookies was called at some point.
        html = (
            "<html><body>"
            "<div class='card'><h3 class='name'></h3>"
            "<span class='cost'>Rs. 4499</span>"
            "<a class='more' href='/p/switch-game-1'>buy</a></div>"
            "<script>document.querySelector('h3.name').textContent = "
            "'Switch Game ' + document.cookie;</script>"
            "</body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html; charset=utf-8"}))

        def profile_for(store_id: str):  # type: ignore[no-untyped-def]
            return replace(
                _test_profile(store_id),
                cookies=(("currency", "INR"),),
                cookie_domain="127.0.0.1",
            )

        adapter = BrowserAdapter(provider, profile_for=profile_for, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert "currency=INR" in outcome.listings[0].title

    async def test_a_profile_without_cookies_sets_none(self, provider: BrowserProvider, server) -> None:
        """The seam must stay opt-in; every other store gets a clean session."""
        base, recorder = server
        html = (
            "<html><body>"
            "<div class='card'><h3 class='name'></h3>"
            "<span class='cost'>Rs. 4499</span>"
            "<a class='more' href='/p/switch-game-1'>buy</a></div>"
            "<script>document.querySelector('h3.name').textContent = "
            "'Switch Game [' + document.cookie + ']';</script>"
            "</body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html; charset=utf-8"}))

        adapter = BrowserAdapter(provider, profile_for=_test_profile, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert "[]" in outcome.listings[0].title


PAGER_CARDS = "".join(
    f'<div class="card"><h3 class="name">Switch Game {i}</h3>'
    f'<span class="cost">Rs. {1999 + i}</span>'
    f'<a class="more" href="/p/game-{i}">buy</a></div>'
    for i in range(6)
)

#: A numeric pager with no `.next` class and a footer containing ">".
#: This is the shape that silently truncated Play-Asia: none of the profile's
#: real selectors match, and the `:has-text('>')` fallback matches the footer.
DEAD_PAGER = (
    f"<html><body><div class='results'>{PAGER_CARDS}</div>"
    "<div class='pager'><a href='#'>1</a><a href='#'>2</a><a href='#'>3</a></div>"
    "<footer><small>Terms &gt; Privacy</small></footer></body></html>"
)

#: The same pager, wired up: clicking "2" really does replace the results.
LIVE_PAGER = (
    f"<html><body><div class='results'>{PAGER_CARDS}</div>"
    "<div class='pager'><a href='#' id='p1'>1</a><a href='#' id='p2'>2</a></div>"
    "<script>document.getElementById('p2').addEventListener('click', (e) => {"
    "  e.preventDefault();"
    "  document.querySelector('.results').innerHTML = Array.from({length: 4}, (_, i) =>"
    '    `<div class="card"><h3 class="name">Switch Game p2-${i}</h3>`'
    '    + `<span class="cost">Rs. ${2500 + i}</span>`'
    '    + `<a class="more" href="/p/page2-${i}">buy</a></div>`).join(\'\');'
    "});</script></body></html>"
)


def _paging_profile(store_id: str):  # type: ignore[no-untyped-def]
    """The test card markup, driven through the real click-paging path."""
    return replace(_test_profile(store_id), next_page=("a.next", ":has-text('>')"))


class TestClickPagination:
    """The path Play-Asia actually uses, and the one nothing covered.

    Its search_urls carry no ``{p}``, so clicking is the ONLY way to advance.
    A click that succeeds without turning the page therefore does not fail --
    it silently re-extracts page 1 until the productivity tracker gives up,
    reporting a large raw-row count and one page of real products.
    """

    async def test_a_click_that_does_not_turn_the_page_ends_paging(
        self, provider: BrowserProvider, server
    ) -> None:
        base, recorder = server
        recorder.plan("/shop", (200, DEAD_PAGER, {"content-type": "text/html"}))

        seen: list[tuple[int, int]] = []

        class Sink:
            def page(self, store_id: str, page: int, count: int) -> None:
                seen.append((page, count))

        adapter = BrowserAdapter(provider, profile_for=_paging_profile, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), Sink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert len(outcome.listings) == 6
        # One extraction. Before the fix this was five: the footer's "Terms >
        # Privacy" was clicked, reported success, and page 1 was re-scraped
        # until four unproductive pages had accumulated.
        assert len(seen) == 1, f"re-scraped page 1 {len(seen)} times: {seen}"

    async def test_a_click_that_does_turn_the_page_keeps_paging(
        self, provider: BrowserProvider, server
    ) -> None:
        """The guard must not break paging that genuinely works."""
        base, recorder = server
        recorder.plan("/shop", (200, LIVE_PAGER, {"content-type": "text/html"}))

        adapter = BrowserAdapter(provider, profile_for=_paging_profile, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        titles = {listing.title for listing in outcome.listings}
        assert any("p2-" in t for t in titles), f"page 2 never reached: {sorted(titles)}"
        assert len(outcome.listings) == 10


class TestBrowserFallback:
    async def test_falls_back_to_bundled_chromium_when_chrome_is_absent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The frozen build ships Chromium precisely so this can happen.

        channel="chrome" is preferred because e2zstore and Play-Asia scrape
        reliably only through real Chrome, but it requires Chrome to be
        installed. Without a fallback the exe's "no Python, no internet"
        promise silently also required "and Chrome".
        """
        from playwright.async_api import Error

        from switch_tracker.adapters.browser import provider as provider_module

        attempts: list[str | None] = []

        class FakeChromium:
            async def launch(self, **kw: object) -> str:
                channel = kw.get("channel")
                attempts.append(channel if isinstance(channel, str) else None)
                if channel is not None:
                    raise Error("Chromium distribution 'chrome' is not found")
                return "bundled-chromium"

        class FakePlaywright:
            chromium = FakeChromium()

            async def stop(self) -> None:
                return None

        class FakeStarter:
            async def start(self) -> FakePlaywright:
                return FakePlaywright()

        monkeypatch.setattr(provider_module, "async_playwright", lambda: FakeStarter())

        instance = provider_module.BrowserProvider()
        browser = await instance.browser()

        assert attempts == ["chrome", None], attempts
        assert browser == "bundled-chromium"
        assert instance.launched_channel == "chromium"

    async def test_prefers_real_chrome_when_it_is_available(self, provider: BrowserProvider) -> None:
        await provider.browser()
        assert provider.launched_channel in {"chrome", "chromium"}


class TestPerStorePageMechanics:
    """The three knobs, exercised through the real adapter."""

    async def test_scroll_pattern_follows_the_profile(self, provider: BrowserProvider, server) -> None:
        """Observed in the browser, not mocked in our own code.

        The page counts real scroll events and writes the tally into the card
        title, so the EXTRACTED title reports how many times the adapter
        actually scrolled. A default profile must still make exactly one
        proportional jump, as it did before this was configurable.
        """
        base, recorder = server
        html = (
            "<html><body>"
            "<div style='height:8000px'></div>"
            "<div class='card'><h3 class='name'>Switch Game S0</h3>"
            "<span class='cost'>Rs. 4499</span>"
            "<a class='more' href='/p/game-a'>buy</a></div>"
            "<script>window.__n = 0;"
            "window.addEventListener('scroll', () => { window.__n++;"
            "  document.querySelector('h3.name').textContent = 'Switch Game S' + window.__n; });"
            "</script></body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html"}))

        async def title_after(profile_for) -> str:  # type: ignore[no-untyped-def]
            adapter = BrowserAdapter(provider, profile_for=profile_for, settle_ms=(0, 0), render_ms=150)
            outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())
            assert isinstance(outcome, (Ok, Partial)), outcome
            return outcome.listings[0].title

        def three_passes(store_id: str):  # type: ignore[no-untyped-def]
            return replace(_test_profile(store_id), scroll_passes=3, scroll_settle_ms=120)

        assert await title_after(_test_profile) == "Switch Game S1"
        assert await title_after(three_passes) == "Switch Game S3"

    async def test_a_networkidle_store_still_loads_a_normal_page(
        self, provider: BrowserProvider, server
    ) -> None:
        """networkidle is opt-in and must not change what gets extracted."""
        base, recorder = server
        html = (
            "<html><body>"
            "<div class='card'><h3 class='name'>Switch Game A</h3>"
            "<span class='cost'>Rs. 4499</span>"
            "<a class='more' href='/p/game-a'>buy</a></div></body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html"}))

        def idle(store_id: str):  # type: ignore[no-untyped-def]
            return replace(_test_profile(store_id), wait_until="networkidle")

        adapter = BrowserAdapter(provider, profile_for=idle, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())
        assert isinstance(outcome, (Ok, Partial)), outcome
        assert len(outcome.listings) == 1

    async def test_a_networkidle_timeout_falls_back_instead_of_losing_the_page(
        self, provider: BrowserProvider, server
    ) -> None:
        """A page that never reaches network idle must still yield its rows.

        Without the fallback, goto raises after its full timeout. CollectService
        gives a browser store 600s, so a handful of such pages exhausts the
        budget and the store records `failed` with zero listings -- worse than
        the degraded load this produces instead.
        """
        base, recorder = server
        # A never-settling fetch loop keeps the network permanently busy, so
        # "networkidle" can never be reached while the DOM is perfectly usable.
        html = (
            "<html><body>"
            "<div class='card'><h3 class='name'>Switch Game A</h3>"
            "<span class='cost'>Rs. 4499</span>"
            "<a class='more' href='/p/game-a'>buy</a></div>"
            "<script>setInterval(() => { fetch('/ping?x=' + Date.now()); }, 100);</script>"
            "</body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html"}))
        recorder.plan("/ping", (200, "{}", {"content-type": "application/json"}))

        def idle(store_id: str):  # type: ignore[no-untyped-def]
            return replace(_test_profile(store_id), wait_until="networkidle")

        adapter = BrowserAdapter(provider, profile_for=idle, settle_ms=(0, 0), render_ms=0)
        # Shorter than the production 45s so the test does not pay for it.
        monkey = adapter_module._GOTO_TIMEOUT_MS
        adapter_module._GOTO_TIMEOUT_MS = 2500
        try:
            outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())
        finally:
            adapter_module._GOTO_TIMEOUT_MS = monkey

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert len(outcome.listings) == 1, "fallback did not salvage the page"

    async def test_a_rejected_url_never_becomes_a_listing(self, provider: BrowserProvider, server) -> None:
        base, recorder = server
        html = (
            "<html><body>"
            + card("Switch Game Real", "Rs. 4499", "/en/mario-kart/13/70abcd")
            + card("Nintendo Switch", "Rs. 4499", "/en/category/switch-games")
            + card("Switch Games Search", "Rs. 4499", "/en/search/switch")
            + "</body></html>"
        )
        recorder.plan("/shop", (200, html, {"content-type": "text/html"}))

        def filtered(store_id: str):  # type: ignore[no-untyped-def]
            return replace(
                _test_profile(store_id),
                reject_url_parts=("/search/", "/category/"),
                require_digit_in_url=True,
            )

        adapter = BrowserAdapter(provider, profile_for=filtered, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        titles = [listing.title for listing in outcome.listings]
        assert titles == ["Switch Game Real"], titles

    async def test_filtering_does_not_trigger_a_premature_stop(
        self, provider: BrowserProvider, server
    ) -> None:
        """The denominator fix, observed end to end.

        18 of 20 rows are category links. Measured against raw rows that is a
        0.10 new-row ratio -- below the tracker's 0.15 threshold -- so the walk
        would end after four healthy pages. Measured against kept rows it is
        1.00 on page 1, and paging continues to the real end of the catalogue.
        """
        base, recorder = server
        real = "".join(card(f"Switch Game {i}", "Rs. 4499", f"/en/g-{i}/13/70{i:04d}") for i in range(2))
        junk = "".join(card("Nintendo Switch", "Rs. 4499", f"/en/category/c-{i}") for i in range(18))
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{real}{junk}</body></html>", {"content-type": "text/html"}),
            (200, f"<html><body>{real}{junk}</body></html>", {"content-type": "text/html"}),
            (200, "<html><body></body></html>", {"content-type": "text/html"}),
        )

        seen: list[int] = []

        class Sink:
            def page(self, store_id: str, page: int, count: int) -> None:
                seen.append(page)

        def filtered(store_id: str):  # type: ignore[no-untyped-def]
            return replace(
                _test_profile(store_id),
                reject_url_parts=("/category/",),
                require_digit_in_url=True,
            )

        adapter = BrowserAdapter(provider, profile_for=filtered, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop?page={{p}}",)), Sink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert len(outcome.listings) == 2
        # Reached the genuinely empty page 3 rather than stopping on the ratio.
        assert 3 in seen, seen


class TestNumericPagerMechanism:
    """Play-Asia's exact mechanism: no CSS pager selectors, numeric text only.

    Its search URLs carry no "{p}", so URL paging is impossible and the click
    path must still be taken even though next_page is empty. With nothing to
    try, _click_next falls straight through to the page-number clicker -- the
    only mechanism the hand-verified sweep used.
    """

    async def test_a_url_without_a_page_placeholder_still_click_pages(
        self, provider: BrowserProvider, server
    ) -> None:
        base, recorder = server
        cards = "".join(card(f"Switch Game {i}", "Rs. 4499", f"/p/g-{i}") for i in range(3))
        html = (
            f"<html><body><div class='results'>{cards}</div>"
            "<div class='pager'><a href='#'>1</a><a href='#' id='n'>2</a></div>"
            "<script>document.getElementById('n').addEventListener('click', (e) => {"
            "  e.preventDefault();"
            "  document.querySelector('.results').innerHTML = Array.from({length: 2}, (_, i) =>"
            '    `<div class="card"><h3 class="name">Switch Game p2-${i}</h3>`'
            '    + `<span class="cost">Rs. 2500</span>`'
            '    + `<a class="more" href="/p/page2-${i}">buy</a></div>`).join(\'\');'
            "  document.getElementById('n').remove();"
            "});</script></body></html>"
        )
        recorder.plan("/search", (200, html, {"content-type": "text/html"}))

        # next_page empty -- exactly Play-Asia's shipped profile.
        adapter = BrowserAdapter(provider, profile_for=_test_profile, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/search",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        titles = {listing.title for listing in outcome.listings}
        assert any("p2-" in t for t in titles), f"numeric pager never fired: {sorted(titles)}"
        assert len(outcome.listings) == 5


class TestScopedCardsWaitForTheRealGrid:
    """Play-Asia, from a home run's diagnose-pager: one card class is used by the
    results grid, the grey loading placeholders AND a "recommended" row.

    Clicking Next swapped the results for placeholders at once, so a fingerprint
    over every card changed instantly and the page counted as turned before its
    results arrived. Slow deep pages yielded only the recommended row, and the
    walk ended at p102 of 139. Cards scoped to the grid, with no fallback, make
    the fingerprint wait for the real page 2.
    """

    async def test_page_two_is_read_only_once_its_results_have_arrived(
        self, provider: BrowserProvider, server
    ) -> None:
        from switch_tracker.adapters.browser.profiles import StoreProfile
        from switch_tracker.core.models import Region

        base, recorder = server
        page1 = "".join(card(f"Switch Game {i}", "Rs. 4499", f"/p/g-{i}") for i in range(3))
        recommended = "".join(card(f"Recommended {i}", "Rs. 999", f"/p/rec-{i}") for i in range(2))
        html = (
            f"<html><body><div id='grid'>{page1}</div>"
            f"<div class='loading'></div><div class='rec'>{recommended}</div>"
            "<button class='next'>Next</button>"
            "<script>document.querySelector('.next').addEventListener('click', (e) => {"
            "  document.getElementById('grid').innerHTML = '';"
            "  document.querySelector('.loading').innerHTML = '<div class=\"card\"></div>'.repeat(3);"
            "  e.target.disabled = true;"
            "  setTimeout(() => {"
            "    document.querySelector('.loading').innerHTML = '';"
            "    document.getElementById('grid').innerHTML = Array.from({length: 2}, (_, i) =>"
            '      `<div class="card"><h3 class="name">Switch Game p2-${i}</h3>`'
            '      + `<span class="cost">Rs. 2500</span>`'
            '      + `<a class="more" href="/p/page2-${i}">buy</a></div>`).join(\'\');'
            "  }, 1500);"
            "});</script></body></html>"
        )
        recorder.plan("/search", (200, html, {"content-type": "text/html"}))

        def scoped(store_id: str) -> StoreProfile:
            return StoreProfile(
                card=("#grid div.card",),
                title=("h3.name",),
                price=("span.cost",),
                link=("a.more",),
                default_region=Region.IN,
                platform_hint=Platform.SWITCH,
                next_page=("button.next",),
                advance_timeout_ms=5000,
            )

        adapter = BrowserAdapter(provider, profile_for=scoped, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/search",)), NullSink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        titles = sorted(listing.title for listing in outcome.listings)
        assert titles == [
            "Switch Game 0",
            "Switch Game 1",
            "Switch Game 2",
            "Switch Game p2-0",
            "Switch Game p2-1",
        ]


class TestTimeBudget:
    """A long walk must not become a lost walk.

    CollectService wraps each store in asyncio.wait_for. When that fires the
    coroutine is cancelled and every page already scraped dies with the frame --
    the store records `failed` with zero rows. The adapter therefore stops
    itself first and returns Partial, which the service persists normally.
    """

    async def test_a_spent_budget_keeps_the_pages_already_collected(
        self, provider: BrowserProvider, server
    ) -> None:
        """The whole point: stop early, but return the rows, not a failure."""
        base, recorder = server
        page1 = "".join(card(f"Switch Game {i}", "Rs. 4499", f"/p/g-{i}") for i in range(4))
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{page1}</body></html>", {"content-type": "text/html"}),
            (
                200,
                "<html><body>" + card("Switch Game X", "Rs. 4499", "/p/gx") + "</body></html>",
                {"content-type": "text/html"},
            ),
        )

        adapter = BrowserAdapter(
            provider,
            profile_for=_test_profile,
            settle_ms=(0, 0),
            render_ms=0,
            time_budget_s=0.0,
        )
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop?page={{p}}",)), NullSink())

        # Partial, not Failed -- Failed makes CollectService record zero and
        # discard four perfectly good listings.
        assert isinstance(outcome, Partial), outcome
        assert len(outcome.listings) == 4
        assert "time budget" in outcome.reason
        assert not any(listing.title[-1] == "X" for listing in outcome.listings)

    async def test_max_pages_caps_the_walk_per_search_url(self, provider: BrowserProvider, server) -> None:
        """The guard that keeps a deep catalogue inside the budget."""
        base, recorder = server
        pages = [
            (
                200,
                "<html><body>"
                + "".join(card(f"Switch Game p{n}-{i}", "Rs. 4499", f"/p/p{n}-{i}") for i in range(3))
                + "</body></html>",
                {"content-type": "text/html"},
            )
            for n in range(1, 8)
        ]
        recorder.plan_pages("/shop", *pages)

        seen: list[int] = []

        class Sink:
            def page(self, store_id: str, page: int, count: int) -> None:
                seen.append(page)

        def capped(store_id: str):  # type: ignore[no-untyped-def]
            return replace(_test_profile(store_id), max_pages=3)

        adapter = BrowserAdapter(provider, profile_for=capped, settle_ms=(0, 0), render_ms=0)
        outcome = await adapter.fetch(shop_store(base, search_urls=(f"{base}/shop?page={{p}}",)), Sink())

        assert isinstance(outcome, (Ok, Partial)), outcome
        assert seen == [1, 2, 3], seen
        assert len(outcome.listings) == 9


# ---------------------------------------------------------- the added stores
#
# These run the REAL shipped profiles against markup shaped like the stores'
# own, rather than against the simplified div.card fixture the tests above
# use. That is the point: what can go wrong with a new store is almost never
# the adapter, it is the four selector lists, and a simplified fixture cannot
# fail on those.


def real_profile(store_id: str, **kw: object):  # type: ignore[no-untyped-def]
    """The shipped profile for a store, with test-only adjustments."""
    from switch_tracker.adapters.browser.profiles import PROFILES

    return replace(PROFILES[store_id], **kw)  # type: ignore[arg-type]


def local_store(store_id: str, base: str, *paths_: str) -> StoreConfig:
    return StoreConfig(
        id=store_id,
        name=store_id,
        base_url=base,
        kind=AdapterKind.BROWSER,
        currency="INR",
        tier=1,
        enabled=True,
        platform_hint=Platform.SWITCH,
        search_urls=tuple(f"{base}{path}" for path in paths_),
    )


def gameland_card(name: str, href: str, was: str | None, now: str) -> str:
    """Flatsome's loop markup: title and price live in their own <li> wrappers.

    The sale shape is what matters -- ``del`` keeps the original price and
    ``ins`` carries the discounted one, both inside the same ``span.price``.
    """
    original = f'<del><span class="amount">{was}</span></del>' if was else ""
    return (
        '<li class="product"><ul class="meta">'
        f'<li class="title"><h2><a href="{href}">{name}</a></h2></li>'
        f'<li class="price-wrap"><span class="price">{original}'
        f'<ins><span class="amount">{now}</span></ins></span></li>'
        "</ul></li>"
    )


def gameland_page(*cards: str) -> str:
    return f'<html><body><ul class="products">{"".join(cards)}</ul></body></html>'


class TestGameLand:
    async def test_records_the_sale_price_not_the_struck_through_original(
        self, provider: BrowserProvider, server
    ) -> None:
        """The single most consequential selector ordering in the profile.

        ``del`` and ``ins`` sit side by side inside one ``span.price``, so a
        price list that reached a bare ``.amount`` first would match the
        struck-through figure -- and a discounted listing would record its
        PRE-sale price. A sale tracker that reports the pre-sale price on every
        sale has failed at the only thing it does, silently and plausibly.
        """
        base, recorder = server
        # ready= is a 15s wait for a container the terminating empty page never
        # sends. Dropping it only removes dead waiting: an empty extraction is
        # what ends the walk either way.
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gameland", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        recorder.plan_pages(
            "/shop",
            (200, gameland_page(gameland_card("Zelda", "/product/zelda/", "₹4,499", "₹3,299")), {}),
            (200, gameland_page(), {}),
        )
        result = await adapter.fetch(local_store("gameland", base, "/shop?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert result.listings[0].native_price == 3299.0

    async def test_a_full_price_listing_still_reads_its_price(
        self, provider: BrowserProvider, server
    ) -> None:
        """Most rows have no ``del`` at all; the ins-first rule must not need one."""
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gameland", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        recorder.plan_pages(
            "/shop",
            (200, gameland_page(gameland_card("Metroid Prime 4", "/product/mp4/", None, "₹4,999")), {}),
            (200, gameland_page(), {}),
        )
        result = await adapter.fetch(local_store("gameland", base, "/shop?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert result.listings[0].native_price == 4999.0

    async def test_accessories_in_the_same_grid_never_become_listings(
        self, provider: BrowserProvider, server
    ) -> None:
        """Scoping the URL to the games category is a reduction, not a guarantee.

        Carry cases and controllers still appear in it, and both name the
        console -- so with this store's SWITCH hint they would classify as
        games on the title alone if the exclusion patterns did not run first.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gameland", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        cards = (
            gameland_card("Zelda TotK", "/product/zelda-totk/", None, "₹4,299"),
            gameland_card("Nintendo Switch Pro Controller", "/product/pro-controller/", None, "₹5,999"),
            gameland_card("Nintendo Switch Carry Case", "/product/case/", None, "₹999"),
            gameland_card("Nintendo Switch OLED Console", "/product/oled/", None, "₹34,999"),
        )
        recorder.plan_pages("/shop", (200, gameland_page(*cards), {}), (200, gameland_page(), {}))
        result = await adapter.fetch(local_store("gameland", base, "/shop?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert [listing.title for listing in result.listings] == ["Zelda TotK"]

    async def test_a_pre_owned_badge_outside_the_title_is_still_read(
        self, provider: BrowserProvider, server
    ) -> None:
        """This store's reason for ``condition_from_context``.

        The badge sits in the card beside the product name, never in it, so a
        title-only read files the whole used shelf as NEW.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gameland", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        # NO whitespace between the badge and the title, deliberately. This is
        # the minified shape, and the one that breaks a naive read: textContent
        # glues its text nodes together with nothing between them, so the card
        # reads "Pre-OwnedZelda TotK" and PRE_OWNED's trailing word boundary
        # never matches. extract.py restores the separators.
        card_html = gameland_card("Zelda TotK", "/product/zelda-totk-used/", None, "₹2,999").replace(
            '<ul class="meta">', '<span class="badge">Pre-Owned</span><ul class="meta">'
        )
        recorder.plan_pages("/shop", (200, gameland_page(card_html), {}), (200, gameland_page(), {}))
        result = await adapter.fetch(local_store("gameland", base, "/shop?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert result.listings[0].condition is Condition.PRE_OWNED
        # And the title genuinely never said so -- otherwise this proves nothing.
        assert "owned" not in result.listings[0].title.lower()

    async def test_the_card_context_carries_separators_between_elements(
        self, provider: BrowserProvider, server
    ) -> None:
        """The property the test above depends on, asserted directly.

        Worth its own test because the failure is invisible from outside: a
        glued-together context is still a full, plausible-looking string, and
        every regex in core/parse that anchors on a word boundary silently
        stops matching against it.
        """
        base, recorder = server
        captured: list[str] = []

        class Spy(BrowserAdapter):
            def _to_listing(self, store, profile, row):  # type: ignore[no-untyped-def]
                captured.append(row.context)
                return super()._to_listing(store, profile, row)

        adapter = Spy(
            provider,
            profile_for=lambda _: real_profile("gameland", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        card_html = gameland_card("Zelda TotK", "/product/zelda-totk/", None, "₹4,299").replace(
            '<ul class="meta">', '<span class="badge">Pre-Owned</span><ul class="meta">'
        )
        recorder.plan_pages("/shop", (200, gameland_page(card_html), {}), (200, gameland_page(), {}))
        await adapter.fetch(local_store("gameland", base, "/shop?page={p}"), NullSink())

        assert captured, "no rows reached _to_listing"
        assert "Pre-Owned Zelda TotK" in captured[0]
        assert "Pre-OwnedZelda" not in captured[0]


def pookie_card(name: str, href: str, price: str) -> str:
    return (
        "<div data-hook='product-item-root'>"
        f"<a data-hook='product-item-product-details-link' href='{href}'>"
        f"<span data-hook='product-item-name'>{name}</span></a>"
        f"<span data-hook='product-item-price-to-pay'>{price}</span>"
        "</div>"
    )


class TestGamePookie:
    async def test_it_is_routed_onto_the_click_path_not_the_url_path(self) -> None:
        """This store has no pagination -- only a "Load more" button.

        Its original ?page= parameter was INERT: it produced a valid-looking
        URL that returned page 1's products every time, so a --pages 3 run
        reported three pages and five unique products. That reads as a working
        walk right up until the count meets the category's own ~88.
        """
        from switch_tracker.adapters.browser.adapter import uses_click_paging
        from switch_tracker.adapters.browser.profiles import PROFILES
        from switch_tracker.config.stores import STORES

        store = next(s for s in STORES if s.id == "gamepookie")
        assert uses_click_paging(PROFILES["gamepookie"], store.search_urls[0]) is True

    async def test_a_grid_with_no_load_more_button_left_ends_the_walk(
        self, provider: BrowserProvider, server
    ) -> None:
        """The real "no more products" signal for a load-more store.

        There is no empty page to run into here -- the grid only ever grows.
        The walk ends when the button is gone, and it must end promptly: a
        store of ~88 products must not spend MAX_PAGES_SAFETY clicks looking
        for a control that is not there.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gamepookie", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        body = pookie_card("Zelda TotK", "/product-page/zelda", "₹4,299") + pookie_card(
            "Metroid Dread", "/product-page/metroid", "₹3,499"
        )
        recorder.plan("/category/nintendo-switch", (200, f"<html><body>{body}</body></html>", {}))
        result = await adapter.fetch(local_store("gamepookie", base, "/category/nintendo-switch"), NullSink())

        assert isinstance(result, Ok)
        assert {listing.title for listing in result.listings} == {"Zelda TotK", "Metroid Dread"}
        # One fetch, not 300: page 1 by goto, then the missing button stops it.
        fetched = [hit for hit in recorder.hits if "/category/nintendo-switch" in hit]
        assert len(fetched) == 1, fetched

    async def test_a_load_more_button_that_grows_the_grid_counts_as_advancing(
        self, provider: BrowserProvider, server
    ) -> None:
        """Load-more APPENDS; every other click-paged store here replaces.

        That distinction matters because _advanced() confirms a page turn by
        fingerprinting the results, and the leading cards never move when a
        grid is appended to. The fingerprint includes the card COUNT for
        exactly this reason, so 2 -> 4 registers as a real advance.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gamepookie", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        first = pookie_card("Zelda TotK", "/product-page/zelda", "₹4,299") + pookie_card(
            "Metroid Dread", "/product-page/metroid", "₹3,499"
        )
        more = pookie_card("Hades", "/product-page/hades", "₹3,299") + pookie_card(
            "Hollow Knight", "/product-page/hollow", "₹1,499"
        )
        # The button appends to the grid and then removes itself, which is what
        # the real control does once the catalogue is exhausted.
        page = (
            f"<html><body><div id='grid'>{first}</div>"
            "<button data-hook='load-more-button'>Load More</button>"
            "<script>document.querySelector(\"[data-hook='load-more-button']\")"
            ".addEventListener('click', function () {"
            f"  document.getElementById('grid').insertAdjacentHTML('beforeend', `{more}`);"
            "  this.remove();"
            "});</script></body></html>"
        )
        recorder.plan("/category/nintendo-switch", (200, page, {}))
        result = await adapter.fetch(local_store("gamepookie", base, "/category/nintendo-switch"), NullSink())

        assert isinstance(result, Ok)
        assert {listing.title for listing in result.listings} == {
            "Zelda TotK",
            "Metroid Dread",
            "Hades",
            "Hollow Knight",
        }

    async def test_a_smaller_json_ld_block_does_not_cap_the_real_card_count(
        self, provider: BrowserProvider, server
    ) -> None:
        """The defect a live run exposed: 24 cards on the page, 5 rows collected.

        GamePookie's JSON-LD block lists a "featured items" snippet, not the
        catalogue -- smaller than the real grid on every page, every time.
        extract() otherwise returns the instant JSON-LD succeeds, so the real
        cards were never even reached. skip_json_ld is what makes this test
        fail without the fix: delete it and this drops to 1 listing.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gamepookie", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        json_ld = (
            '<script type="application/ld+json">'
            '{"@type": "Product", "name": "Hades - Nintendo Switch", '
            '"url": "/product-page/hades", "offers": {"price": "3299"}}'
            "</script>"
        )
        body = (
            json_ld
            + pookie_card("Hades", "/product-page/hades", "₹3,299")
            + pookie_card("Metroid Dread", "/product-page/metroid", "₹3,499")
        )
        recorder.plan("/category/nintendo-switch", (200, f"<html><body>{body}</body></html>", {}))
        result = await adapter.fetch(local_store("gamepookie", base, "/category/nintendo-switch"), NullSink())

        assert isinstance(result, Ok)
        assert {listing.title for listing in result.listings} == {"Hades", "Metroid Dread"}

    async def test_an_unlabelled_import_is_not_asserted_to_be_indian_stock(
        self, provider: BrowserProvider, server
    ) -> None:
        """Region is a different PRODUCT here, not a tag on one.

        GamePookie sells US, Asian and Japanese pressings out of the same
        category and most listings do not say which. Defaulting to IN would
        merge editions that are genuinely not interchangeable.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("gamepookie", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        body = pookie_card("Zelda TotK", "/product-page/zelda", "₹4,299") + pookie_card(
            "Metroid Dread (Japan)", "/product-page/metroid-jp", "₹3,499"
        )
        recorder.plan_pages(
            "/category/nintendo-switch",
            (200, f"<html><body>{body}</body></html>", {}),
            (200, "<html><body></body></html>", {}),
        )
        result = await adapter.fetch(
            local_store("gamepookie", base, "/category/nintendo-switch?page={p}"), NullSink()
        )

        assert isinstance(result, Ok)
        by_title = {listing.title: listing.region for listing in result.listings}
        assert by_title["Zelda TotK"] is Region.UNKNOWN
        # A title that DOES say still wins -- the default is a floor, not a cap.
        assert by_title["Metroid Dread (Japan)"] is Region.JP


class TestCexIndia:
    async def test_a_plainly_titled_listing_is_still_stored_as_pre_owned(
        self, provider: BrowserProvider, server
    ) -> None:
        """CeX's whole catalogue is second-hand and none of it says so.

        Driven through the simple card fixture carrying the REAL profile's
        ``default_condition`` rather than through cex_in's own selectors: those
        are unverified guesses awaiting a live diagnostic, and this test is
        about the condition mechanism, which must keep passing when they are
        replaced.
        """
        from switch_tracker.adapters.browser.profiles import PROFILES

        assert PROFILES["cex_in"].default_condition is Condition.PRE_OWNED

        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda store_id: replace(
                _test_profile(store_id), default_condition=PROFILES["cex_in"].default_condition
            ),
            settle_ms=(0, 0),
            render_ms=0,
        )
        body = card("Mario Kart World", "₹4,499", "/product-detail/mario-kart-world") + card(
            "Zelda TotK", "₹3,299", "/product-detail/zelda-totk"
        )
        recorder.plan_pages(
            "/search", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(local_store("cex_in", base, "/search?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert len(result.listings) == 2
        assert {listing.condition for listing in result.listings} == {Condition.PRE_OWNED}

    async def test_products_differing_only_by_query_id_stay_separate_listings(
        self, provider: BrowserProvider, server
    ) -> None:
        """The defect a live --pages 3 run exposed: 69 scraped, 1 kept.

        CeX routes its whole catalogue through /product-detail and identifies
        products only by ?id=. sku_from_url drops the query for every other
        store -- correctly, since tracking parameters churn -- so every row
        derived the SKU "product-detail", _dedupe kept the last one, and the
        run reported Ok with a single listing. Nothing raised.

        Both halves are asserted here, because either alone is useless: the
        SKUs must differ, AND the stored URL must keep the id or it points at
        a page that does not exist.
        """
        from switch_tracker.adapters.browser.profiles import PROFILES

        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda store_id: replace(
                _test_profile(store_id), sku_url_params=PROFILES["cex_in"].sku_url_params
            ),
            settle_ms=(0, 0),
            render_ms=0,
        )
        body = card("Mario Kart World", "₹4,499", "/product-detail?id=847362") + card(
            "Zelda TotK", "₹3,299", "/product-detail?id=551200"
        )
        recorder.plan_pages(
            "/search", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(local_store("cex_in", base, "/search?page={p}"), NullSink())

        assert isinstance(result, Ok)
        assert {listing.sku for listing in result.listings} == {"847362", "551200"}
        assert all("id=" in listing.url for listing in result.listings)

    async def test_tracking_parameters_are_still_stripped_from_the_url(
        self, provider: BrowserProvider, server
    ) -> None:
        """A whitelist, not "keep the query string".

        If churning parameters survived into the URL or the SKU, the same
        product would mint a brand-new listing every run and every price
        series would restart at one point, with nothing reporting an error.
        """
        base, recorder = server
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda store_id: replace(_test_profile(store_id), sku_url_params=("id",)),
            settle_ms=(0, 0),
            render_ms=0,
        )
        body = card("Mario Kart World", "₹4,499", "/product-detail?id=847362&utm_source=x&sid=99")
        recorder.plan_pages(
            "/search", (200, f"<html><body>{body}</body></html>", {}), (200, "<html></html>", {})
        )
        result = await adapter.fetch(local_store("cex_in", base, "/search?page={p}"), NullSink())

        assert isinstance(result, Ok)
        url = result.listings[0].url
        assert url.endswith("/product-detail?id=847362")
        assert "utm_source" not in url and "sid=" not in url
        assert result.listings[0].sku == "847362"

    async def test_a_store_without_the_opt_in_still_drops_the_whole_query(
        self, provider: BrowserProvider, server
    ) -> None:
        """The default for the other nine browser stores is unchanged."""
        base, recorder = server
        adapter = BrowserAdapter(provider, profile_for=_test_profile, settle_ms=(0, 0), render_ms=0)
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Zelda TotK', '₹4,299', '/p/zelda?ref=abc')}</body></html>", {}),
            (200, "<html></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())

        assert isinstance(result, Ok)
        assert "?" not in result.listings[0].url
        assert result.listings[0].sku == "zelda"

    async def test_an_asserted_condition_does_not_leak_to_other_stores(
        self, provider: BrowserProvider, server
    ) -> None:
        """The seam is per-profile. A store that asserts nothing still infers."""
        base, recorder = server
        adapter = BrowserAdapter(provider, profile_for=_test_profile, settle_ms=(0, 0), render_ms=0)
        recorder.plan_pages(
            "/shop",
            (200, f"<html><body>{card('Mario Kart World', '₹4,499', '/p/1')}</body></html>", {}),
            (200, "<html></html>", {}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())

        assert isinstance(result, Ok)
        assert result.listings[0].condition is Condition.NEW


def amazon_card(asin: str, title: str, price: str) -> str:
    return (
        f'<div data-component-type="s-search-result" data-asin="{asin}" class="s-result-item">'
        f'<h2><a class="a-link-normal s-no-outline" href="/dp/{asin}?ref=sr_1_1">'
        f"<span>{title}</span></a></h2>"
        f'<span class="a-price"><span class="a-offscreen">{price}</span></span>'
        "</div>"
    )


def amazon_page(*cards: str, extra: str = "") -> str:
    return (
        "<html><head><title>Amazon.in : Nintendo Switch</title></head>"
        f'<body><div class="s-main-slot">{"".join(cards)}{extra}</div></body></html>'
    )


AMAZON_RUSH_HOUR_HTML = (
    "<html><head><title>Amazon.in</title></head><body>"
    "<p>It's rush hour and traffic is piling up on that page. "
    "Please try again in a short while.</p>"
    "</body></html>"
)


class TestAmazonIndiaRushHour:
    async def test_exact_rush_hour_interstitial_fails_stops_pagination_and_writes_diagnostics(
        self, provider: BrowserProvider, server, data_dir: Path
    ) -> None:
        import json

        base, recorder = server
        recorder.plan_pages(
            "/s",
            (
                503,
                AMAZON_RUSH_HOUR_HTML,
                {
                    "content-type": "text/html; charset=utf-8",
                    "retry-after": "30",
                    "x-amz-rid": "TESTRID123",
                    "set-cookie": "session-id=secret-token-value; HttpOnly",
                },
            ),
            (200, amazon_page(amazon_card("B0TEST0002", "Zelda TotK - Switch", "₹4,299")), {}),
        )
        recorder.plan(
            "/s-second",
            (200, amazon_page(amazon_card("B0TEST0003", "Mario Kart 8 - Switch", "₹4,499")), {}),
        )

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )
        store = local_store(
            "amazon_in",
            base,
            "/s?i=videogames&rh=n%3A976460031&page={p}",
            "/s-second?page={p}",
        )
        result = await adapter.fetch(store, NullSink())

        assert isinstance(result, Failed), result
        assert "rush-hour/traffic interstitial" in result.reason.lower()
        assert "503" in result.reason
        assert "Fix a broken store" not in result.reason

        # Stopped immediately after page 1: no page 2, no retries, no second search URL.
        page_hits = [hit for hit in recorder.hits if hit.startswith("/s")]
        assert len(page_hits) == 1, page_hits
        assert "page=1" in page_hits[0]

        diag = data_dir / "diagnostics"
        assert (diag / "amazon_in.html").exists()
        assert (diag / "amazon_in.png").exists()
        meta_path = diag / "amazon_in-interstitial.json"
        assert meta_path.exists()

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["store_id"] == "amazon_in"
        assert meta["page_number"] == 1
        assert meta["requested_url"].endswith("/s?i=videogames&rh=n%3A976460031&page=1")
        assert meta["final_url"].endswith("/s?i=videogames&rh=n%3A976460031&page=1")
        assert meta["page_title"] == "Amazon.in"
        assert "rush hour" in meta["page_text_excerpt"].lower()
        assert meta["status"] == 503
        headers = meta["response_metadata"]["headers"]
        assert headers.get("retry-after") == "30"
        assert headers.get("x-amz-rid") == "TESTRID123"
        assert "set-cookie" not in headers
        assert "secret-token-value" not in meta_path.read_text(encoding="utf-8")

    async def test_rush_hour_variation_is_detected_and_stops_immediately(
        self, provider: BrowserProvider, server
    ) -> None:
        base, recorder = server
        variation_html = (
            "<html><head><title>Amazon.in</title></head><body>"
            "<p>It\u2019s rush hour and heavy traffic is slowing down that page. "
            "Please try again in a short while.</p>"
            "</body></html>"
        )
        recorder.plan_pages(
            "/s",
            (503, variation_html, {"content-type": "text/html; charset=utf-8"}),
            (200, amazon_page(amazon_card("B0TEST0002", "Zelda TotK - Switch", "₹4,299")), {}),
        )
        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )
        result = await adapter.fetch(local_store("amazon_in", base, "/s?page={p}"), NullSink())

        assert isinstance(result, Failed), result
        assert "rush-hour/traffic interstitial" in result.reason.lower()
        page_hits = [hit for hit in recorder.hits if hit.startswith("/s")]
        assert len(page_hits) == 1, page_hits

    async def test_rush_hour_on_page_two_returns_partial_and_stops_pagination(
        self, provider: BrowserProvider, server, data_dir: Path
    ) -> None:
        base, recorder = server
        page1 = amazon_page(
            amazon_card("B0TEST0001", "Mario Kart 8 Deluxe - Nintendo Switch", "₹4,499"),
            amazon_card("B0TEST0002", "Zelda Tears of the Kingdom - Nintendo Switch", "₹4,299"),
        )
        page3 = amazon_page(amazon_card("B0TEST0003", "Metroid Dread - Nintendo Switch", "₹3,499"))
        recorder.plan_pages(
            "/s",
            (200, page1, {"content-type": "text/html; charset=utf-8"}),
            (503, AMAZON_RUSH_HOUR_HTML, {"content-type": "text/html; charset=utf-8"}),
            (200, page3, {"content-type": "text/html; charset=utf-8"}),
        )

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )
        result = await adapter.fetch(local_store("amazon_in", base, "/s?page={p}"), NullSink())

        assert isinstance(result, Partial), result
        assert {item.sku for item in result.listings} == {"B0TEST0001", "B0TEST0002"}
        assert "rush-hour/traffic interstitial" in result.reason.lower()
        assert "p2" in result.reason
        page_hits = [hit for hit in recorder.hits if hit.startswith("/s")]
        assert len(page_hits) == 2, page_hits
        assert (data_dir / "diagnostics" / "amazon_in-p2.html").exists()
        assert (data_dir / "diagnostics" / "amazon_in-p2-interstitial.json").exists()

    async def test_normal_amazon_search_page_processes_normally_even_with_traffic_in_title(
        self, provider: BrowserProvider, server, data_dir: Path
    ) -> None:
        base, recorder = server
        page1 = amazon_page(
            amazon_card("B0TEST0001", "Rush Hour Traffic Jam - Nintendo Switch", "₹2,499"),
            amazon_card("B0TEST0002", "Mario Kart 8 Deluxe - Nintendo Switch", "₹4,499"),
        )
        empty_page2 = amazon_page(
            extra="<p>No results for your search. Try checking your spelling or use more general terms.</p>"
        )
        recorder.plan_pages(
            "/s",
            (200, page1, {"content-type": "text/html; charset=utf-8"}),
            (200, empty_page2, {"content-type": "text/html; charset=utf-8"}),
        )

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )
        result = await adapter.fetch(local_store("amazon_in", base, "/s?page={p}"), NullSink())

        assert isinstance(result, Ok), result
        assert {item.sku for item in result.listings} == {"B0TEST0001", "B0TEST0002"}
        assert not (data_dir / "diagnostics" / "amazon_in-interstitial.json").exists()
        assert not (data_dir / "diagnostics" / "amazon_in-p2-interstitial.json").exists()

    async def test_legitimate_empty_amazon_page_is_not_classified_as_rush_hour_interstitial(
        self, provider: BrowserProvider, server, data_dir: Path
    ) -> None:
        base, recorder = server
        empty = amazon_page(
            extra=(
                "<p>No results for nintendo switch games. "
                "Try checking your spelling or use more general terms.</p>"
            )
        )
        recorder.plan_pages("/s", (200, empty, {"content-type": "text/html; charset=utf-8"}))

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )
        result = await adapter.fetch(local_store("amazon_in", base, "/s?page={p}"), NullSink())

        assert isinstance(result, Failed), result
        assert "rush-hour/traffic interstitial" not in result.reason.lower()
        assert "page loaded but nothing extracted" in result.reason
        assert not (data_dir / "diagnostics" / "amazon_in-interstitial.json").exists()

    async def test_unrelated_amazon_error_page_is_not_classified_as_rush_hour_interstitial(
        self, provider: BrowserProvider, server, data_dir: Path
    ) -> None:
        base, recorder = server
        not_found = (
            "<html><head><title>Page Not Found</title></head><body>"
            "<p>Sorry! We couldn't find that page. Try searching or go to Amazon's home page.</p>"
            "</body></html>"
        )
        recorder.plan_pages("/s", (404, not_found, {"content-type": "text/html; charset=utf-8"}))

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in", ready=None),
            settle_ms=(0, 0),
            render_ms=0,
        )
        result = await adapter.fetch(local_store("amazon_in", base, "/s?page={p}"), NullSink())

        assert isinstance(result, Failed), result
        assert "rush-hour/traffic interstitial" not in result.reason.lower()
        assert not (data_dir / "diagnostics" / "amazon_in-interstitial.json").exists()

    async def test_rush_hour_failure_and_partial_preserve_existing_history_and_stock_in_db(
        self, provider: BrowserProvider, server, tmp_path: Path
    ) -> None:
        from switch_tracker.core import db
        from switch_tracker.services.collect import CollectService
        from switch_tracker.web import queries

        base, recorder = server
        conn = db.connect(tmp_path / "amazon-history.db")
        db.ensure_schema(conn)
        try:
            adapter = BrowserAdapter(
                provider,
                profile_for=lambda _: real_profile("amazon_in"),
                settle_ms=(0, 0),
                render_ms=0,
            )
            svc = CollectService(conn, adapters={AdapterKind.BROWSER: adapter}, fx=None)
            store = local_store("amazon_in", base, "/s?page={p}")

            # Run 1: healthy collection of 2 games.
            recorder.plan_pages(
                "/s",
                (
                    200,
                    amazon_page(
                        amazon_card("B0TEST0001", "Mario Kart 8 Deluxe - Nintendo Switch", "₹4,499"),
                        amazon_card("B0TEST0002", "Zelda TotK - Nintendo Switch", "₹4,299"),
                    ),
                    {"content-type": "text/html; charset=utf-8"},
                ),
                (200, amazon_page(), {"content-type": "text/html; charset=utf-8"}),
            )
            await svc.run([store])
            assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM price_point").fetchone()[0] == 2

            # Run 2: rush-hour interstitial on page 1 -> Failed, history & in-stock preserved.
            recorder.plan_pages(
                "/s",
                (503, AMAZON_RUSH_HOUR_HTML, {"content-type": "text/html; charset=utf-8"}),
            )
            await svc.run([store])

            health = queries.health(conn)
            assert health["stores"][0]["status"] == "failed"
            assert health["stores"][0]["listings_found"] == 0
            assert "rush-hour/traffic interstitial" in (health["stores"][0]["detail"] or "").lower()
            assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM price_point").fetchone()[0] == 2
            in_stock = queries.listings(conn, queries.ListingQuery(in_stock_only=True))
            assert {row["raw_title"] for row in in_stock["rows"]} == {
                "Mario Kart 8 Deluxe - Nintendo Switch",
                "Zelda TotK - Nintendo Switch",
            }

            # Run 3: page 1 collects 1 game, page 2 hits rush-hour interstitial -> Partial,
            # game 1 gets a new price point and unseen game 2 remains in stock.
            recorder.plan_pages(
                "/s",
                (
                    200,
                    amazon_page(
                        amazon_card("B0TEST0001", "Mario Kart 8 Deluxe - Nintendo Switch", "₹4,199"),
                    ),
                    {"content-type": "text/html; charset=utf-8"},
                ),
                (503, AMAZON_RUSH_HOUR_HTML, {"content-type": "text/html; charset=utf-8"}),
            )
            await svc.run([store])

            health = queries.health(conn)
            assert health["stores"][0]["status"] == "partial"
            assert health["stores"][0]["listings_found"] == 1
            assert "rush-hour/traffic interstitial" in (health["stores"][0]["detail"] or "").lower()
            assert conn.execute("SELECT COUNT(*) FROM price_point").fetchone()[0] == 3
            in_stock = queries.listings(conn, queries.ListingQuery(in_stock_only=True))
            assert {row["raw_title"] for row in in_stock["rows"]} == {
                "Mario Kart 8 Deluxe - Nintendo Switch",
                "Zelda TotK - Nintendo Switch",
            }
        finally:
            conn.close()

    async def test_temporary_navigation_timeout_is_not_classified_as_rush_hour_interstitial(
        self, provider: BrowserProvider, monkeypatch: pytest.MonkeyPatch, data_dir: Path
    ) -> None:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        adapter = BrowserAdapter(
            provider,
            profile_for=lambda _: real_profile("amazon_in"),
            settle_ms=(0, 0),
            render_ms=0,
        )

        async def fail_timeout(*args: object, **kwargs: object) -> None:
            raise PlaywrightTimeoutError("Page.goto: Timeout 45000ms exceeded.")

        monkeypatch.setattr(adapter, "_goto", fail_timeout)
        result = await adapter.fetch(
            local_store("amazon_in", "http://127.0.0.1:9", "/s?page={p}"), NullSink()
        )

        assert isinstance(result, Failed), result
        assert "rush-hour/traffic interstitial" not in result.reason.lower()
        assert "TimeoutError" in result.reason
        assert not (data_dir / "diagnostics" / "amazon_in-interstitial.json").exists()

    async def test_other_stores_do_not_use_amazon_interstitial_detection(
        self, adapter: BrowserAdapter, server, data_dir: Path
    ) -> None:
        base, recorder = server
        recorder.plan_pages(
            "/shop",
            (200, AMAZON_RUSH_HOUR_HTML, {"content-type": "text/html; charset=utf-8"}),
        )
        result = await adapter.fetch(shop_store(base), NullSink())

        assert isinstance(result, Failed)
        assert "rush-hour/traffic interstitial" not in result.reason.lower()
        assert "page loaded but nothing extracted" in result.reason
        assert not (data_dir / "diagnostics" / "gamestheshop-interstitial.json").exists()
