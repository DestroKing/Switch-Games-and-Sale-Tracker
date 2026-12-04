# Feature Brief: Rarity Radar (`/rarity`)

## 1. Problem & Target User
- **Target user:** Indian Nintendo Switch & Switch 2 physical game buyers and collectors using SwitchDeals India.
- **Problem:** On the main Deals page, buyers can find today's lowest price, but they cannot easily tell whether a physical cartridge is **genuinely drying up / going out of print in India** (so they should buy it soon before it vanishes or gets scalped) versus widely available retail stock.
- **Solution:** A dedicated **Rarity Radar** page (`/rarity`) that highlights genuinely scarce, pre-owned-only, and out-of-print physical games in the Indian market using transparent, explainable tiers and concrete **"Why it's rare"** evidence chips — without altering the main Deals page's filtering, sorting, or layout logic.

## 2. Non-Goals (v1)
- No opaque `0–100` black-box rarity score.
- No external paid/keyed metadata APIs (IGDB/RAWG/PriceCharting) in v1 — piggyback on the existing free `blawar/titledb` JSON already fetched by `cover_fetch.py`.
- No changes to main Deals table/grid/filter/watchlist mechanics (only clean navigation entry points to `/rarity`).
- No declaring Switch 2 titles "Out of Print" (too new; they get a separate `Low Supply` tier instead).
- No letting single-store third-party Amazon.in price outliers trigger rarity on price alone.

## 3. Data & Metadata Enrichment
1. **Additive schema columns (`core/db.py` `_migrate`):**
   - `game.release_date TEXT` (ISO `YYYY-MM-DD`, nullable)
   - `game.publisher TEXT` (nullable)
2. **TitleDB enrichment (`services/cover_fetch.py`):**
   - Retain `releaseDate` (`YYYYMMDD` → `YYYY-MM-DD`) and `publisher` when parsing `blawar/titledb` `US.en.json` (72.9% coverage on India Switch 1 titles, zero extra HTTP requests or API keys).
   - Backfill `game.release_date` and `game.publisher` alongside `game.cover_url` during `Fetch covers` (and via a lightweight idempotent DB enrichment pass when `titledb_covers.json` is already cached).

## 4. Explainable Rarity Tiers & Anti-Shovelware Guards

### Scope
- **Default scope:** Currently **buyable in India** (`india_buyable_stores >= 1`, respecting existing `_IN_STOCK` = `in_stock=1` + `_STILL_LISTED` + `_FRESH` + `s.enabled=1`).
- **Secondary tabs/views:**
  1. `Buy Soon` *(default — currently buyable in India with corroborated scarcity)*
  2. `Pre-Owned Only` *(0 NEW buyable in India, >=1 PRE_OWNED buyable)*
  3. `OOP Classics` *(Switch 1, released >=3 yrs ago, <=2 India NEW stores)*
  4. `Restocked` *(was 0–1 buyable India stores in an earlier run and is now back at >=2 India stores — catches reprints like Metroid Dread)*
  5. `Recently Gone` *(historically in stock in India, now 0 buyable — shows import fallback price if available)*
  6. `Low Supply (SW2)` *(Switch 2 titles with 1–2 buyable India stores, never labeled OOP)*

### Tier Classification (India market)
- **Tier 1 — `Pre-Owned Only (India)`:** `india_new_buyable == 0` AND `india_used_buyable >= 1` (Switch 1 only; Switch 2 falls under `Low Supply` to avoid mislabeled pre-owned launches).
- **Tier 2 — `Vanishing / Buy Soon` (Switch 1):** `india_new_buyable IN (1, 2)` **AND** at least **one corroborating signal** (anti-shovelware guard):
  - **OOS pressure:** Listed as out-of-stock at `>= 1` other Indian store (`india_oos_stores >= 1`), **OR**
  - **Historical depletion:** Previously in stock at more Indian stores (`india_peak_stores > india_buyable_stores`), **OR**
  - **Age + Print/Demand:** Released `>= 3` years ago (`release_date` known) **AND** corroborated by real physical demand (`import_stores >= 1` OR `best_price >= ₹1,800` OR known physical publisher), **OR**
  - **Limited-print release:** Raw title carries a boutique limited-print marker (`Limited Run`, `LRG`, `Red Art`, `Strictly Limited`, `SLG`, `Super Rare`).
  - *(Note: Release age alone NEVER flags a game with `>= 3` buyable India NEW stores, so Nintendo evergreen reprints like Mario Kart 8 Deluxe never false-positive.)*
- **Tier 3 — `Low Supply` (Switch 2):** `platform == 'SWITCH2'` AND `india_buyable_stores IN (1, 2)` AND (`india_oos_stores >= 1` OR `import_stores >= 1` OR `best_price >= ₹2,000`).
- **Tier 4 — `Restocked`:** Historically dropped to `<= 1` buyable India stores after being tracked (or was 0 buyable) and is now back at `>= 2` buyable India stores.
- **Tier 5 — `Recently Gone (India)`:** `india_buyable_stores == 0` AND `india_ever_in_stock_stores >= 1` (shown on the `Recently Gone` tab with optional import fallback from Play-Asia / VGP / PNP Games).

### Evidence Chips ("Why it's rare") & Buyer Protection
Every card/row displays 2–4 plain-English chips derived directly from the SQL metrics:
- `1 India store left (NEW)` / `2 India stores left` / `Pre-owned only in India` / `Sold out in India` / `Back in stock (N stores)`
- `Peaked at N India stores` (when `india_peak_stores > india_buyable_stores`)
- `OOS at N India stores` (when `india_oos_stores >= 1`)
- `Released YYYY (Ny old)` (when `release_date` is known)
- `Limited print` (when boutique publisher tag matched)
- **Scalper / Price-Premium Guard:** `⚠ +X% above tracked low (₹Y)` when cheapest India price is `>= 20%` and `>= ₹500` above its tracked low (excluding single-store outliers), plus `Cheaper to import: ~₹X incl. 31% customs (Store)` when an abroad store's **landed price (`inr_price * 1.3098`, i.e. +30.98% customs duty)** still beats India's current price.
- **1-Click `☆ Watch`:** Every card on `/rarity` reuses the existing browser-local / admin Watchlist so buyers can watch sold-out or overpriced games for a reprint/restock.

## 5. Navigation & UI Design
- **Separate page:** `GET /rarity` rendered via a dedicated `rarity.html` + `static/js/rarity.js`, sharing `app.css` tokens, dark/light theme toggle, Joy-Con branding, and footer.
- **Multiple entry points (zero Deals regression risk):**
  1. Topbar navigation links (`Deals` | `Rarity Radar`) on both `/` and `/rarity`.
  2. A compact **"Rarity Radar"** quick-link pill/stat on `/` (in the `#stats` bar or section header) linking directly to `{{ base }}/rarity`.
- **Controls on `/rarity`:**
  - View tabs: `Buy Soon` (default) | `Pre-Owned Only` | `OOP Classics` | `Recently Gone` | `Low Supply (SW2)`
  - Search box, Platform toggle (`Both` | `Switch` | `Switch 2`), Sort (`Most scarce`, `Price low → high`, `Price high → low`, `Oldest release`, `Title A–Z`), and clicking any game opens the existing Game Detail Drawer or links to the store.
- **Transparency banner:** Concise 1-line note explaining that scarcity is based on tracked Indian retail stock + release age, not official Nintendo print numbers.

## 6. Security, Performance, Privacy & Ops
- **CloudGuard (`web/guard.py`):** Add `/rarity` and `/api/rarity` to `PUBLIC_GET` (read-only, zero admin exposure).
- **Caching (`web/cache.py`):** Serve `/api/rarity` through the existing run-keyed `ReadCache` (ETag + `Cache-Control`), guarded by `deps.db_lock`.
- **Performance:** Compute per-game India/import stock aggregates in one SQLite CTE query with `LIMIT`/`OFFSET` pagination (no Python full-table scans).
- **Accessibility:** WCAG 2.2 AA contrast in dark & light themes, semantic `<nav aria-label="Primary">`, `aria-current="page"`, keyboard-accessible tabs/cards, responsive mobile layout with zero horizontal overflow.

## 7. Implementation Slices
1. **Slice 1 (Metadata):** Add `release_date` + `publisher` columns in `core/db.py`, retain & backfill them in `services/cover_fetch.py`, plus unit tests.
2. **Slice 2 (Backend Query & API):** Add `queries.rarity()` in `web/queries.py` (or `web/rarity.py`), wire `GET /rarity` + `GET /api/rarity`, add to `PUBLIC_GET` in `guard.py`, plus unit + dry-run audit against real `tracker.db`.
3. **Slice 3 (Frontend Page & Entry Points):** Create `rarity.html` + `static/js/rarity.js`, add topbar nav + quick-link entry point on `index.html`, style in `app.css`, and add Playwright browser smoke test for `/rarity` (desktop + mobile + cloud anonymous mode).
4. **Slice 4 (Verify & Review):** Full `pytest`, `ruff check`, `ruff format --check`, `mypy`, fresh pre-commit code review, then open PR.
