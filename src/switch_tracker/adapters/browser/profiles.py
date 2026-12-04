from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from switch_tracker.adapters.browser import overrides as profile_overrides
from switch_tracker.core.models import Condition, Platform, Region

#: Playwright's own accepted values, mirrored so a typo in a profile is a type
#: error at check time rather than an exception on a live scrape.
WaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle"]


@dataclass(frozen=True, slots=True)
class StoreProfile:
    card: tuple[str, ...]
    title: tuple[str, ...]
    price: tuple[str, ...]
    link: tuple[str, ...]
    default_region: Region = Region.IN
    platform_hint: Platform | None = None
    #: Asserted condition for a shop whose whole catalogue is one condition,
    #: overriding what the listing text says -- or fails to say.
    #:
    #: Same shape as ``default_region``: a fact about the retailer that reading
    #: the page cannot recover. Deliberately rare -- ``Condition`` notes that at
    #: least one real shop sells both out of one catalogue, so per-store
    #: assertion is wrong for the normal case.
    default_condition: Condition | None = None
    #: Infer condition from the whole CARD's text, not the title alone.
    #:
    #: Opt-in, and that is the point. GameLand puts "Pre-owned" in a badge the
    #: title cannot see. But ``PRE_OWNED`` matches a bare word-boundary "used",
    #: and an Amazon search card carries "6 used & new offers" under the price
    #: -- enabling this globally would relabel much of Amazon as second-hand,
    #: silently and permanently.
    condition_from_context: bool = False
    out_of_stock: tuple[str, ...] = ()
    #: Cookie banners and interstitials to click away before scraping.
    dismiss: tuple[str, ...] = ()
    #: Wait for this before scraping; usually the results container.
    ready: str | None = None
    #: When set, paging CLICKS this instead of substituting {p} into a URL.
    #: Some storefronts render page 2+ entirely client-side with no
    #: navigation, so a page query parameter silently returns page 1 forever.
    next_page: tuple[str, ...] = ()
    #: (name, value) pairs set on ``cookie_domain`` before the first navigation.
    #:
    #: This is a CORRECTNESS mechanism, not a convenience. A store that prices
    #: per session decides its currency from these, so ``StoreConfig.currency``
    #: is only true if the session is pinned to match it. Getting this wrong
    #: does not fail -- it records another currency's numbers as rupees.
    #:
    #: Lives on the profile rather than in BrowserProvider so one store's
    #: session needs cannot leak into every other store's context.
    cookies: tuple[tuple[str, str], ...] = ()
    cookie_domain: str = ""

    # --- Page mechanics. Every default below reproduces what BrowserAdapter did
    # when these were hardcoded, so a profile that sets none of them behaves
    # exactly as it did before they existed. That is the regression contract,
    # and test_browser_logic asserts it for every store but the one that opts in.

    #: Playwright's goto() readiness condition. "networkidle" is for storefronts
    #: whose results arrive by XHR after the document is parsed; on those,
    #: "domcontentloaded" returns before a single product exists. It is slower
    #: and can fail to settle on a page that polls, so it is opt-in per store
    #: rather than raised globally -- and BrowserAdapter falls back once when it
    #: times out, because losing a page beats losing the store's whole budget.
    wait_until: WaitUntil = "domcontentloaded"
    #: 1 == one proportional scrollTo, which is what every store did before.
    #: >1 switches to that many viewport-sized scrollBy steps: a lazily-loaded
    #: grid extends the document as it fills, so a single proportional jump
    #: lands mid-page and stops triggering further loads.
    scroll_passes: int = 1
    #: Pause between those steps. Unused at scroll_passes == 1.
    scroll_settle_ms: int = 0
    #: Overrides BrowserAdapter's render pause after scrolling. None keeps the
    #: adapter default. Lower it only where paging is click-verified: there,
    #: _advanced() has already confirmed the results changed, so the full pause
    #: is largely idling.
    render_ms: int | None = None
    #: Substrings that mark an href as NOT a product -- category and search
    #: links that sit inside product cards on some storefronts. Without this the
    #: classifier keeps them: a nav link titled "Nintendo Switch" plus a SWITCH
    #: platform_hint classifies as GAME.
    #:
    #: Deliberately substring matching and not a regex. The filter must fail
    #: OPEN: an unmatched URL is kept, so a wrong rule leaves junk in the
    #: database, which is recoverable. A mis-anchored regex fails CLOSED and
    #: silently deletes an entire store's listings, which is not.
    reject_url_parts: tuple[str, ...] = ()
    #: Product URLs on some stores always carry a numeric id. Where that holds,
    #: its absence is a reliable "this is not a product" signal.
    require_digit_in_url: bool = False
    #: Overrides BrowserAdapter.DEFAULT_TIME_BUDGET_S for this store. None keeps
    #: the default. Raise it only for a catalogue genuinely worth a long walk --
    #: a browser store holds one of four concurrency slots for its whole run.
    #:
    #: MUST stay below CollectService.DEFAULT_BROWSER_DEADLINE_S. Above it, the
    #: service's hard timeout fires first, cancels the coroutine, and every page
    #: already scraped is discarded. A test asserts this for every profile.
    time_budget_s: float | None = None
    #: Hard cap on pages walked PER SEARCH URL. None means only the adapter's
    #: global safety bound applies.
    #:
    #: A guard, not a tuning knob: a store that pages deeply can exhaust the
    #: collection deadline, and the service discards a timed-out store's rows
    #: entirely. Capping keeps a known-large catalogue inside the budget so its
    #: results are persisted rather than thrown away.
    max_pages: int | None = None

    #: When True, the SKU is derived from URL *and* inferred region, not the
    #: URL alone.
    #:
    #: Play-Asia lists separate region editions of one title (Asia English,
    #: Asia Chinese, Japan, US, ...) as separate search-result cards, but every
    #: one of them links to the SAME product page -- region only appears in
    #: the card's title text, never in the href. Deriving the SKU from the URL
    #: alone therefore gives every regional edition the same SKU: `_dedupe`
    #: keeps only the last one seen, and even if it didn't, `listing` has
    #: UNIQUE(store_id, sku), so the persist step would upsert them into one
    #: row regardless. Region is modelled everywhere else in this codebase as
    #: a genuinely different, non-interchangeable product (core/models.py),
    #: so silently merging them is data loss, not a cosmetic duplicate.
    sku_includes_region: bool = False

    #: Query parameters that ARE the product id here. Both effects are needed
    #: or neither helps: the SKU derives from them, and they are the only query
    #: parameters kept on the stored URL.
    #:
    #: CeX routes its whole catalogue through ``/product-detail?id=NNNN``.
    #: Dropping the query -- right everywhere else -- gave every row the path
    #: tail "product-detail", so UNIQUE(store_id, sku) folded the shop into one
    #: listing: a live run scraped 69 products, kept 1, and reported Ok.
    #:
    #: A whitelist, not "keep the query": tracking parameters churn, and one in
    #: the SKU mints a new listing every run and restarts every price series.
    sku_url_params: tuple[str, ...] = ()

    #: Skip JSON-LD and go straight to the CSS selectors.
    #:
    #: extract() prefers JSON-LD everywhere because it is the layer least
    #: likely to break on a redesign -- it exists for search engines, not
    #: layout, so this must stay opt-out rather than reordered globally.
    #:
    #: GamePookie needs the opt-out: confirmed via diagnose_extraction.py, its
    #: JSON-LD block lists 5 products (a "featured items" SEO snippet, not the
    #: catalogue) while the same page's CSS selectors find 24 real cards.
    #: extract() returns the instant ANY layer succeeds, so every page was
    #: silently capped at 5 regardless of how well paging or scrolling worked.
    skip_json_ld: bool = False

    #: How long a click-paged store's Next gets to replace the results before
    #: the click counts as a no-op (the end). None keeps the adapter's 4s.
    advance_timeout_ms: int | None = None


PROFILES: dict[str, StoreProfile] = {
    "amazon_in": StoreProfile(
        # data-component-type is Amazon's own hook and markedly more stable
        # than their generated class names.
        card=(
            "div[data-component-type='s-search-result']",
            "div.s-result-item[data-asin]:not([data-asin=''])",
        ),
        title=("h2 a span", "h2 span", "[data-cy='title-recipe'] span"),
        price=("span.a-price span.a-offscreen", "span.a-price-whole", ".a-color-price"),
        link=("h2 a", "a.a-link-normal.s-no-outline", "a[href*='/dp/']"),
        out_of_stock=(":has-text('Currently unavailable')",),
        platform_hint=Platform.SWITCH,
        ready="div.s-main-slot",
        dismiss=("input[data-action-type='DISMISS']", "button:has-text('Continue shopping')"),
    ),
    "flipkart": StoreProfile(
        # Flipkart's classes are generated and rotate. Anchor on structure and
        # href shape instead; the /p/ path segment has been stable for years.
        card=("div[data-id]", "div._1sdMkc", "a[href*='/p/']:has(img)"),
        title=("a[title]", "div.KzDlHZ", "a.wjcEIp", "div._4rR01T"),
        price=("div.Nx9bqj", "div._30jeq3", "div._4b5DiR"),
        link=("a[href*='/p/']",),
        out_of_stock=(":has-text('Sold Out')", ":has-text('Coming Soon')"),
        platform_hint=Platform.SWITCH,
        ready="div[data-id], a[href*='/p/']",
        dismiss=("button._2KpZ6l._2doB4z", "span._30XB9F", "button:has-text('X')"),
    ),
    "playasia": StoreProfile(
        # Play-Asia prices per session. Without these it quotes its default
        # currency, and the collector would write those numbers into
        # price_point.native_price under native_currency='INR' -- a wrong price
        # that is indistinguishable from a real one forever after. This is what
        # makes StoreConfig.currency='INR' true rather than merely asserted.
        cookies=(("currency", "INR"), ("country", "IN")),
        cookie_domain=".play-asia.com",
        # The only store that sets any of these. Each value is what the
        # hand-verified sweep (then a separate script; now
        # `scripts/scrape_check.py playasia`) used and the collector did not --
        # which is why the two disagreed on the same site.
        #
        # networkidle: results arrive by XHR, so domcontentloaded returns before
        # any product exists. Opt-in per store because it is slower and can fail
        # to settle; BrowserAdapter._goto falls back once when it does.
        wait_until="networkidle",
        # Two viewport-sized steps rather than one proportional jump: the grid
        # grows as it hydrates, so a single 60%-of-scrollHeight jump lands
        # mid-document and stops pulling more in.
        scroll_passes=2,
        scroll_settle_ms=600,
        # 500 rather than the 1200 default. Measured: pages 2+ cost ~9.8s each,
        # of which ~3.6s was fixed waiting. Safe to shorten here specifically
        # because _click_next verifies the page turned before we get here --
        # this pause is for the tail of the grid, not for the page itself.
        render_ms=500,
        # Category and search links sit inside the result cards here, and the
        # classifier cannot reject them -- one titled "Nintendo Switch" plus
        # this store's SWITCH hint is a textbook GAME. Product URLs always
        # carry a numeric id, so its absence is a reliable negative.
        reject_url_parts=("/search/", "/category/"),
        require_digit_in_url=True,
        # FULL CATALOGUE. The live page reports 139 pages of ~36 results, but
        # only about the first 98 carry prices: from halfway through p98 to the
        # end every product is unpriced (checked by hand on a home run), so the
        # walk ending at ~p99 with ~3,300 listings IS the whole buyable
        # catalogue -- an empty page is the end, not a failure. 150 leaves
        # headroom for the catalogue growing between runs.
        #
        # Sorting cannot help choose a better subset -- Play-Asia's sort control
        # writes a URL FRAGMENT (#fc=o:3), which is never sent to the server, so
        # there is no orderable URL to ship. And because paging is click-only
        # with no page parameter, reaching page 100 costs 99 page loads first:
        # depth is strictly sequential. Partial coverage would therefore always
        # be the SAME arbitrary half, every run.
        #
        # Measured cost: 24s for page 1 (networkidle) plus ~8.5s each after,
        # so 139 pages is roughly 20 minutes. That is a deliberate trade, not an
        # oversight -- see time_budget_s below, and prefer running this store on
        # its own from "Collect specific stores" rather than on every collection.
        max_pages=150,
        # 24 + 138 x 8.5 = ~1200s, plus margin. Below the service's 1500s
        # deadline so the adapter stops itself first and returns Partial with
        # everything collected.
        time_budget_s=1320.0,
        sku_includes_region=True,
        # Ordered narrowest-first, and that ordering is load-bearing:
        # from_selectors takes the FIRST card selector that yields rows, so a
        # bare ".item" ahead of these would win on any page where a nav or
        # breadcrumb element carries that class. "div.item" and
        # ".item-list-view .item" are the two that were verified by hand
        # against the live site; bare ".item" stays last as a fallback rather
        # than being deleted, since it costs nothing once it cannot pre-empt.
        # Confirmed against the live page, not guessed. Every previous entry
        # here matched ZERO elements; extraction only worked because it fell
        # through to "[class*='product']", which matches 488 elements of page
        # furniture, carousels and nav. That over-broad selector is also what
        # broke pagination: _click_next verifies a page turn by fingerprinting
        # the first few cards, and with furniture at the top of the list the
        # fingerprint never changed, so a successful click read as a failure.
        #
        # SCOPED TO THE RESULTS GRID, and with no fallbacks. A home run's
        # diagnose-pager showed the 74 "div.pa-modern-product-item" on page 1
        # are three things: 36 search results in #pa-modern-products-container,
        # 30 grey loading placeholders in .pa-loading-state, and 8 "recommended"
        # cards repeated on every page. _advanced() fingerprints the FIRST card
        # selector that matches, so clicking Next swapped results for
        # placeholders, the fingerprint changed at once, and the page counted as
        # turned before its results arrived. Deep pages load slowest, so from
        # about p97 only the recommended row was read; four pages of repeats
        # later the tracker ended the walk at p102 of 139. A fallback selector
        # would bring this back: while the grid is empty mid-load the
        # fingerprint would fall through to it and read "turned" again.
        card=("#pa-modern-products-container div.pa-modern-product-item",),
        title=(".item-name a", ".product-name a", "a.title", "h3 a", ".title", "a[href*='/en/']"),
        price=(".price-value", ".item-price .amount", ".product-price", ".price"),
        # ".product-item a" comes from the hand-verified sweep. It sits before
        # the generic href fallback and after the specific ones, so it can only
        # fire where the precise selectors already missed.
        link=(
            ".item-name a",
            ".product-name a",
            "a.title",
            "h3 a",
            ".product-item a",
            "a[href*='/en/']",
        ),
        out_of_stock=(".out-of-stock", ".sold-out", ":has-text('Sold out')", ":has-text('Out of stock')"),
        default_region=Region.ASIA_EN,
        platform_hint=Platform.SWITCH,
        # The real product container, confirmed live. The previous value listed
        # ".product-item, .search-item, div.item" -- the first two match ZERO
        # elements on this site and "div.item" matches exactly one piece of page
        # furniture, so the probe was satisfied instantly by something that is
        # not a product. It never waited for anything, which is worse than
        # waiting too long: extraction could run against a grid that had not
        # rendered, and nothing would say so.
        ready="#pa-modern-products-container div.pa-modern-product-item",
        # Deep pages take longer than the default 4s to replace the results,
        # and a click that does not change them in time reads as the end of
        # the catalogue. The real end is a disabled Next, which returns at once.
        advance_timeout_ms=20_000,
        # Confirmed on the live page: a visible, semantically-named button, with
        # "1" / "139" siblings reporting position and total. Strictly better
        # than the numeric-text fallback this replaces -- it cannot be confused
        # with the Slick carousel's "1 2 3 4" buttons, which sit in the same
        # document and which a text-matching clicker would happily press.
        #
        # An earlier version of this list began with a bare ":has-text('>')".
        # Unscoped, that matches every element containing the character --
        # html and body included -- so `.last` resolved to a footer <small>
        # reading "Terms > Privacy", clicked it, and reported success.
        next_page=("button.pa-pagination-next",),
    ),
    "gamestheshop": StoreProfile(
        # Confirmed from a real dump: this site has stable "ak-" class names.
        card=("div.ak-card",),
        title=("a.ak-card-title", ".ak-card-title"),
        price=("span.ak-card-priceVal", ".ak-card-price"),
        link=("a.ak-card-title", "a[href^='/product/']"),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="div.ak-card",
    ),
    "gamenation": StoreProfile(
        # Confirmed from a real dump. Next.js with CSS-module class names that
        # carry a per-build hash, so matched by substring rather than exactly.
        # The original guess used lowercase "/products/"; the real links are
        # "/Products/" with a capital P, and CSS attribute matching is
        # case-sensitive by default -- which is why this silently matched
        # nothing while the page rendered real listings the whole time.
        card=("a[class*='productCard' i]", "a[href*='/Products/' i]"),
        title=("h3[class*='productTitle' i]", "h3"),
        # Current and struck-through old price are separate, similarly-named
        # spans. Pick the current one.
        price=("span[class*='currentPrice' i]", "span[class*='price' i]"),
        link=("a[class*='productCard' i]", "a[href*='/Products/' i]"),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="a[class*='productCard' i]",
        # Confirmed: the page query parameter does nothing at all -- pages
        # 1/2/3 came back byte-for-byte identical. The real control is a
        # client-side button, and unlike mcubegames it is aria-labelled.
        next_page=("button[aria-label='Next page']",),
    ),
    "mcubegames": StoreProfile(
        # Confirmed from a real dump. Tailwind utility classes only, no
        # semantic per-component names, and the product link wraps the image
        # and the title in two separate <a> tags rather than one card.
        # "/product/" singular is the real path; the guess used the plural.
        card=("div.bg-card", "a[href^='/product/']"),
        title=("p.line-clamp-2", "p"),
        price=("span.font-semibold", "span"),
        link=("a[href^='/product/']",),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="div.bg-card, a[href^='/product/']",
        # Confirmed: pages 1/2/3 identical, producing a 14-item result from a
        # 42-page catalogue. The next control has no text and no aria-label,
        # just a chevron icon, so it is targeted by that icon's class.
        next_page=("button:has(svg.lucide-chevron-right)",),
    ),
    "e2zstore": StoreProfile(
        # A WooCommerce storefront whose Store API is not exposed, so it is
        # scraped through the theme's standard woocommerce-loop-* class names
        # rather than through /wp-json. Those names are theme-level and stable.
        card=("div.product-small.product", "div.product"),
        title=(".woocommerce-loop-product__title a", ".woocommerce-loop-product__title"),
        # ins wraps the DISCOUNTED price when one exists; plain .amount is the
        # regular price. Sale price first, or a discounted row reports its
        # struck-through original.
        price=("span.price ins .amount", "span.price .amount"),
        link=("a.woocommerce-LoopProduct-link", "a.woocommerce-loop-product__link"),
        out_of_stock=(":has-text('Out of stock')", ".outofstock"),
        platform_hint=Platform.SWITCH,
        ready="div.product-small.product",
        # /page/{p}/ works here, but the theme also renders a real next link;
        # keeping it lets paging survive the URL scheme changing.
        next_page=("a.next.page-number", "a.next", "ul.page-numbers a.next"),
    ),
    "gameland": StoreProfile(
        # Another WooCommerce theme scraped rather than fetched, like e2zstore,
        # but on the Flatsome theme: products carry "li.title" and
        # "li.price-wrap" wrappers the default Woo theme does not.
        card=("ul.products li.product", "li.product"),
        title=("li.title h2 a", ".woocommerce-loop-product__title", "h2 a"),
        # ins wraps the DISCOUNTED figure when a sale is running; the
        # struck-through original sits in a del beside it. Sale price MUST come
        # first, or every discounted row records its pre-sale price and the one
        # event this whole tracker exists to notice is the one it misses.
        price=(
            "li.price-wrap .price ins .amount",
            "li.price-wrap .price .amount",
            ".price",
        ),
        link=("li.title h2 a", "a.woocommerce-LoopProduct-link"),
        out_of_stock=(":has-text('Out of stock')",),
        ready="ul.products li.product",
        platform_hint=Platform.SWITCH,
        # The only store that opts in, and the reason the seam exists. GameLand
        # marks used stock with a badge and a category strip inside the card
        # rather than in the product name, so a title-only read files its
        # entire pre-owned shelf as NEW.
        condition_from_context=True,
    ),
    "gamepookie": StoreProfile(
        # Wix. Its generated class names are hashed and rotate per deploy, but
        # data-hook attributes are Wix's OWN test hooks and survive that --
        # the same reasoning that anchors Amazon on data-component-type.
        card=("[data-hook='product-item-root']",),
        title=("[data-hook='product-item-name']",),
        price=(
            "[data-hook='product-item-price-to-pay']",
            "[data-hook='sr-product-item-price-to-pay']",
        ),
        link=(
            "[data-hook='product-item-product-details-link']",
            "a[href*='/product-page/']",
        ),
        out_of_stock=(":has-text('Out of Stock')",),
        ready="[data-hook='product-item-root']",
        platform_hint=Platform.SWITCH,
        # Confirmed via diagnose_extraction.py: this page's JSON-LD block lists
        # only 5 products (a "featured items" SEO snippet, not the catalogue),
        # while the CSS selectors on the SAME page find 24 real cards. Without
        # this, extract() takes the 5 JSON-LD rows and returns before the
        # selectors ever run -- which is why click-paging alone did not fix the
        # count: the page was climbing, but every page was still read as 5.
        skip_json_ld=True,
        # No pagination at all -- a "Load more" button at the end of the grid,
        # confirmed live. That is why ?page=2 existed as a link and still
        # returned page 1's products.
        #
        # Load-more APPENDS rather than replaces, so page N holds pages 1..N.
        # Already handled: _advanced() fingerprints card COUNT as well as the
        # first few hrefs, so 24 -> 48 reads as a real advance.
        next_page=(
            "[data-hook='load-more-button']",
            "button[data-hook='load-more-button']",
            "button:has-text('Load More')",
        ),
        # Required BY the button, not merely helpful: it sits below the grid,
        # so the page has to be scrolled to the bottom before there is anything
        # to click. A single proportional jump lands mid-document on a grid
        # that grows every time the button is pressed.
        scroll_passes=4,
        scroll_settle_ms=600,
        # NOT Region.IN, and this is the load-bearing setting for this store.
        # GamePookie is an importer: US, Asian and Japanese pressings sit in the
        # same category as domestic stock, and most listings never say which.
        # Defaulting to IN would assert a region the store never claimed, and
        # region is modelled here as a genuinely different product -- so a wrong
        # one is not a mislabel, it merges two things that are not the same.
        # UNKNOWN is the honest answer; infer_region still upgrades the rows
        # whose titles DO say.
        default_region=Region.UNKNOWN,
    ),
    "cex_in": StoreProfile(
        # Scored against the live page: "div.search-product-card" matched 17,
        # the other two matched zero. Working selector first -- from_selectors
        # takes the first that yields rows (see the playasia card= comment);
        # the zero-matchers stay as fallbacks in case the site reverts.
        card=("div.search-product-card", "[data-testid='search-product-card']", "article.product-card"),
        title=("[data-testid='product-title']", "h2.card-title", ".product-main-title"),
        price=("[data-testid='sell-price']", ".product-main-price", ".price"),
        link=("a[href*='/product-detail']", "a[href*='/product/']"),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        # Must name a selector that MATCHES. Pointing this at the two
        # zero-matchers cost the full 15s wait on every page: 18.1s per page.
        ready="div.search-product-card",
        platform_hint=Platform.SWITCH,
        # CeX sells only pre-owned stock and, for that reason, labels none of
        # it -- titles read "Mario Kart World", so inference returns NEW for
        # the whole catalogue. The fact belongs to the retailer, so it lives here.
        default_condition=Condition.PRE_OWNED,
        # Confirmed live: a --pages 3 run scraped 69 products and kept ONE.
        # Every CeX URL is /product-detail?id=NNNN, so the path tail is the
        # same string for the whole catalogue and dedupe collapsed all of it.
        sku_url_params=("id",),
    ),
    "gamesbaba": StoreProfile(
        # Confirmed live on DotShowroom category pages: each product card is an
        # <a href="/product/..."> wrapping a tw-line-clamp-2 title and a
        # .pricingSection p rupee price.
        card=("a[href^='/product/']",),
        title=("p.tw-line-clamp-2", "p"),
        price=(".pricingSection p", ".pricingSection"),
        link=("a[href^='/product/']",),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="a[href^='/product/']",
    ),
    "swamitechhub": StoreProfile(
        # Confirmed live on /games?platform=nintendo: each card is an
        # <a id="product-..."> with h3 title, span.text-base.font-black current
        # price (distinct from span.line-through MRP), and NEW/PRE-OWNED badges.
        card=("a[id^='product-']", "a[href^='/product/']"),
        title=("h3",),
        price=("span.text-base.font-black",),
        link=("a[id^='product-']", "a[href^='/product/']"),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="a[id^='product-']",
        condition_from_context=True,
        # Numeric buttons stop at 3 behind an ellipsis ("1 2 3 ... 12"); target
        # the right-chevron Next button directly so all 12 pages are walked.
        next_page=("button:has(svg path[d^='M9 5'])",),
    ),
    "ulgworld": StoreProfile(
        # Confirmed live on /categories/switch-games/products & switch-2-games/products.
        card=("div.product-card",),
        title=(".product-card-middle a", "a.product-name", "a[href*='/products/']:not(.product-image)"),
        price=(".product-card-bottom .product-price", ".product-price"),
        link=("a.product-image", "a[href*='/products/']"),
        out_of_stock=(":has-text('Out of Stock')",),
        platform_hint=Platform.SWITCH,
        ready="div.product-card",
    ),
    "levelupgames": StoreProfile(
        # Confirmed live on Zoho Commerce Nintendo category page.
        card=("article.theme-product-box-content",),
        title=(".theme-product-name h2 a", ".theme-product-name a"),
        price=("span.theme-product-total-price-label", "[data-zs-selling-price]"),
        link=(".theme-product-name a", "a[href^='/products/']"),
        out_of_stock=(":has-text('Out of stock')", ":has-text('Out of Stock')", "[data-zs-stock='0']"),
        platform_hint=Platform.SWITCH,
        ready="article.theme-product-box-content",
    ),
    "playhq": StoreProfile(
        # Confirmed live on /brands/nintendo (~30 items loaded via infinite scroll
        # + optional Load-more button; scroll_passes pulls all batches in cleanly).
        card=("a.ez-product-card",),
        title=("h3", "h2", "p.font-medium", "p"),
        price=("p.font-semibold", "strong"),
        link=("a.ez-product-card",),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=Platform.SWITCH,
        ready="a.ez-product-card",
        scroll_passes=6,
        scroll_settle_ms=800,
        next_page=("button:has-text('Load more')",),
    ),
    "gamestrade": StoreProfile(
        # Confirmed live on /shop; uses official data-testid='product-card' and
        # NEXT button pagination. platform_hint stays None because /shop mixes
        # PS5 and Switch titles, and max_pages=4 bounds the walk across the
        # PS5-heavy catalogue so trailing non-Switch pages don't waste budget.
        card=("a[data-testid='product-card']",),
        title=("h3", "h2", "p"),
        price=("span.text-gold", "span.font-black"),
        link=("a[data-testid='product-card']",),
        out_of_stock=(":has-text('Out of Stock')", ":has-text('Sold Out')"),
        platform_hint=None,
        ready="a[data-testid='product-card']",
        next_page=("button:has-text('NEXT')",),
        max_pages=4,
    ),
}


def effective_profile(store_id: str) -> StoreProfile | None:
    """The built-in profile with any clicked-in corrections PREPENDED.

    Prepending rather than replacing is deliberate: a correction found through
    the picker should be tried first, but must not require the person making
    it to also re-supply a whole working profile.
    """
    base = PROFILES.get(store_id)
    if base is None:
        return None

    found = profile_overrides.read().get(store_id)
    if not found:
        return base

    def merged(field: str, existing: tuple[str, ...]) -> tuple[str, ...]:
        extra = found.get(field)
        if not extra:
            return existing
        return tuple(extra) + tuple(c for c in existing if c not in extra)

    return replace(
        base,
        card=merged("card", base.card),
        title=merged("title", base.title),
        price=merged("price", base.price),
        link=merged("link", base.link),
    )
