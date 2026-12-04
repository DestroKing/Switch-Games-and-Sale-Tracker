# Public-Readiness Overhaul (FE & BE)

**Branch:** `feat/public-readiness-overhaul`  
**Status:** Planned / In Progress  
**Related docs:** `docs/application-improvement-plan.md` (R1, R4), `docs/cloud-deploy.md` (complementary to C2–C10; preserves local-first `LocalOnly` guard)

---

## 1. Problem, Users & Non-Goals

- **Problem:** Switch Tracker now tracks 35 stores, ~7.5k games, and ~116k price points locally, but several backend and frontend gaps block a polished, public-ready experience:
  1. Disabled or stale stores (whose last `ok` run is days/weeks old) can still appear `in_stock = 1` and win `"best price"` in `games()` (**R1**).
  2. Read endpoints (`/api/games`, `/api/listings`, `/api/movers`, `/api/facets`, `/api/summary`, `/api/health`) recompute SQLite queries on every hit with no `ETag`, `Cache-Control`, or response compression.
  3. Visitors can expand a single listing's sparkline, but cannot view a **game-level multi-store price history chart** or compare all stores cleanly in a dedicated detail drawer.
  4. `app.js` has grown to ~1,600 lines in a single file, making further UI changes harder to maintain and test.
  5. Mobile (`<= 720px`) Watchlist is now responsive, but **Games** and **Movers** tables still require horizontal scrolling; listings' `image_url` box art isn't surfaced; and basic public metadata (favicon, OpenGraph tags, disclaimer footer) is missing.
- **Target user:** Solo admin/operator using the local dashboard today, plus future read-only public visitors browsing deals on desktop and mobile.
- **Non-goals:**
  - Cloud deployment, Caddy/VPS setup, or replacing `LocalOnly` middleware (covered by `docs/cloud-deploy.md` C2–C10).
  - User accounts, login, or server-side multi-user watchlists.
  - Introducing a JS bundler, npm toolchain, or third-party charting library.

---

## 2. Architecture & Grounding Notes

Verified against current `main` (`918f34d`):
- `listing.image_url` already exists in SQLite (`core/db.py:66`) with >50% coverage in live data.
- `queries._DISPLAY_TITLE` already selects the shortest `NEW` listing title per matched game (`web/queries.py:324-329`).
- `queries._IN_STOCK` currently checks `latest.in_stock = 1 AND latest.run_id >= COALESCE((SELECT MAX(rs.run_id) ...), 0)` without checking `store.enabled = 1` or run freshness (`web/queries.py:187-191`).
- `/api/history?id=<listing_id>` exists for single listings; no game-level multi-store history endpoint exists yet.
- `web/app.py` must never import Playwright or adapters (`tests/test_import_boundary.py`), and `GZipMiddleware` must not buffer `/events` (`text/event-stream`).
- SQLite `games()` relies on the single-`MIN(_BEST_RANK)` bare-column invariant; any new scalar projection (such as `image_url`) must remain a scalar subquery, never a second aggregate (`MAX()`/`MIN()`).

---

## 3. Ordered TODO Plan

### Backend Overhaul (Slices B1–B3)

- [x] **B1 — R1 Stale-Offer & Disabled-Store Correctness** (`web/queries.py`, `tests/test_queries.py`)
  - Define `STALE_AFTER_DAYS = 3` in `web/queries.py`.
  - Update `_STILL_LISTED` / `_IN_STOCK` (where alias `s` is `store`, `l` is `listing`, `latest` is `price_point`) so a listing is buyable (`in_stock = 1`) only when:
    - `latest.in_stock = 1`
    - `s.enabled = 1`
    - The store has an `'ok'` run `r_ok` with `latest.run_id >= last_ok_run_id` AND `COALESCE(r_ok.finished_at, r_ok.started_at) >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 days')`.
  - Ensure historical/disabled offers remain visible (not deleted), but are marked `in_stock = 0`, lose `_BEST_RANK`, and are excluded by `in_stock_only=True`.
  - Verify existing tests that insert historical fixture timestamps (e.g., `2026-01-01`) handle freshness cleanly (use relative timestamps or explicit `now` helper / `stale_after_days` default that doesn't break unrelated fixtures without weakening R1).

- [x] **B2 — Run-Keyed HTTP Caching (`ETag` / `304`) & SSE-Safe `GZip`** (`web/app.py`, `web/routers/data.py`, `web/cache.py`)
  - Add a lightweight run-keyed read cache (`web/cache.py`) keyed on `(data_version, endpoint, normalized_query_params)` where `data_version` is derived from `MAX(run.id)` + `COALESCE(MAX(run.finished_at), '')` + `COUNT(*)` of `store` enabled state (fast O(1) lookup).
  - Add `ETag` (weak ETag incorporating `data_version` and request URL) and `Cache-Control: public, max-age=60, stale-while-revalidate=300` to read-only `/api/summary`, `/api/health`, `/api/movers`, `/api/facets`, `/api/games`, `/api/listings`, `/api/game-history`; return `304 Not Modified` when `If-None-Match` matches.
  - Add SSE-safe GZip compression middleware in `web/app.py` (compresses JSON/HTML/CSS/JS >= 500 bytes while bypassing `/events` / `text/event-stream`).

- [x] **B3 — Game-Level Price History API & Box-Art `image_url` in `games()`** (`web/queries.py`, `web/routers/data.py`)
  - Add `queries.game_history(conn, game, platform)` returning chronologically ordered price points across all listings of a matched game (`listing_id`, `store_id`, `store`, `condition`, `region`, `ships_from_abroad`, `captured_at`, `inr_price`, `in_stock`) using `idx_pp_listing_time`.
  - Expose `GET /api/game-history?game=<key>&platform=<SWITCH|SWITCH2>`.
  - Add `_IMAGE_URL` scalar subquery in `queries.games()` (preferring in-stock `NEW` listing with non-empty `http(s)` `image_url`), preserving SQLite's single-`MIN()` bare-column rule.

### Frontend Overhaul (Slices F1–F3)

- [x] **F1 — Modularize `app.js` into Native ES Modules** (`web/static/js/`, `web/templates/index.html`)
  - Split `src/switch_tracker/web/static/app.js` into focused ES modules (no build step):
    - `js/dom.js` — `$`, `esc`, `safeHref`, `safeImg`, `num`, `inr`, `relTime`, `skeleton`, `importBadge`, `tags`
    - `js/api.js` — `api()` fetch helper and SSE stream helpers
    - `js/state.js` — shared dashboard state, URL query sync (`readUrl`, `pageParams`, `filterParams`)
    - `js/collector.js` — Collector fleet health rendering & toggle
    - `js/movers.js` — Movers panel, store filter, and mobile cards
    - `js/watchlist.js` — Watchlist panel, filters, notifications, and controls
    - `js/drawer.js` — Game Detail Drawer & vanilla SVG multi-store price history chart
    - `js/catalog.js` — Games & Listings tables, facets, chips, pagination, box-art thumbnails
    - `js/actions.js` — Run status, progress bar, worker actions, SSE reconnect
    - `js/main.js` — Bootstrapping & event wiring
  - Update `index.html` to load `<script type="module" src="/static/js/main.js?v={{ asset_version }}"></script>` and remove the legacy monolith once verified.

- [x] **F2 — Game Detail Drawer, Multi-Store SVG Price Chart & Box-Art Thumbnails** (`web/static/js/drawer.js`, `catalog.js`, `app.css`, `index.html`)
  - Clicking a game title (or details action) opens an accessible `<dialog>` slide-over drawer with:
    - Box art (lazy-loaded with clean monogram fallback), title, platform tag, best price / lowest-ever callout, and Watch button.
    - **Vanilla SVG multi-store price history chart** (powered by `/api/game-history`) with distinct styling for India vs Import stores, hover/focus summary, and an accessible screen-reader text summary.
    - Side-by-side store comparison list (store, condition, region, stock status, price, external link).
    - Full keyboard support (`Escape` closes, focus trapped/returned to triggering button).
  - Render compact lazy-loaded box-art thumbnails (`loading="lazy"`, `decoding="async"`, `referrerpolicy="no-referrer"`) in Games rows with graceful fallback on missing/broken images.

- [x] **F3 — Mobile Cards for Games & Movers + Meta Tags & Trust Footer** (`web/static/app.css`, `web/templates/index.html`)
  - Apply stacked zero-overflow mobile card layouts (`<= 720px`) to **Games** and **Movers** tables so mobile visitors never scroll horizontally.
  - Add inline SVG favicon, OpenGraph/description meta tags, and a compact trust/disclaimer footer explaining update cadence and import shipping/customs caveats.

---

## 4. Testing & Regression Check Plan

### Automated Backend & Static Gates
1. **Unit & API tests (`uv run pytest`):**
   - **R1:** Disabled store offer is `in_stock=0` and does not win `games()` best offer; offer from an `'ok'` run older than 3 days is `in_stock=0` and loses to a fresh higher-priced offer; offer from yesterday remains `in_stock=1`.
   - **Cache & ETag:** First request returns `200` + `ETag` + `Cache-Control`; repeat with `If-None-Match` returns `304`; inserting a new `run` changes the `ETag` and invalidates cached response.
   - **GZip & SSE:** JSON responses >= 500 bytes compress when `Accept-Encoding: gzip` is sent; `/events` SSE remains `text/event-stream` without buffering.
   - **Game history & `image_url`:** `/api/game-history` returns multi-store points in chronological order; `games()` returns `image_url` while passing the bare-column invariant test.
   - **Import boundary:** `tests/test_import_boundary.py` passes (no Playwright/adapter imports in `switch_tracker.web.app`).
2. **Static checks:** `uv run ruff check .`, `uv run ruff format --check` on all touched Python files, `uv run mypy`.

### Browser Regression Check (Playwright — Desktop `1440×900` & Mobile `390×844`)
Run an automated Playwright check against a live local server (fixture or read-only DB copy) verifying:
1. **Zero errors:** 0 console errors, 0 uncaught page errors, 0 failed network requests (all ES modules return HTTP 200).
2. **Existing features (regression):**
   - Collector fleet summary & `"Show all N stores"` toggle (with focus preservation).
   - Watchlist `"All | Deals / At target"` filter, `"Show all"` toggle, and focus preservation.
   - Quick-jump summary stat cards scroll without topbar occlusion and move focus to target heading.
   - Games / Every listing view toggle, search box, `India only` filter, and URL persistence across reload.
   - Movers store filter dropdown.
3. **New features:**
   - Game Detail Drawer opens from a game row, fetches `/api/game-history`, renders the SVG chart + store offers, and closes on `Escape` with focus returned.
   - Box-art thumbnails render (or fall back cleanly) with zero broken layout.
   - **Zero horizontal overflow:** `document.documentElement.scrollWidth <= window.innerWidth` at both `1440×900` and `390×844` across Watchlist, Movers, and Games.
