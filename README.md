# Switch Games and Sale Tracker

Price, stock, and historical-low tracker for Nintendo Switch and Switch 2 **physical cartridges** across Indian retailers and international import stores. Runs locally as a zero-config desktop/CLI dashboard or in the cloud as a public read-only web app backed by SQLite, FastAPI, and isolated scraper worker processes.

**[Live Demo → switch-deals.duckdns.org](https://switch-deals.duckdns.org/)**

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Tests](https://github.com/DestroKing/Switch-Games-and-Sale-Tracker/actions/workflows/tests.yml/badge.svg)](https://github.com/DestroKing/Switch-Games-and-Sale-Tracker/actions/workflows/tests.yml)
[![CI Platforms](https://img.shields.io/badge/CI-Linux%20x64%20%2B%20ARM64-2ea44f?logo=githubactions&logoColor=white)](.github/workflows/tests.yml)
[![Ruff](https://img.shields.io/badge/lint%20%26%20format-ruff-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![mypy](https://img.shields.io/badge/type%20check-mypy%20strict-blue)](pyproject.toml)
[![Playwright](https://img.shields.io/badge/browser%20tests-Playwright-45ba4b?logo=playwright&logoColor=white)](tests/test_browser_smoke.py)

---

## Key Features

- **35 enabled retailers (36 configured):** Tracks Indian physical cartridge shops alongside international import stores (**Play-Asia**, **PNP Games**, **VideoGamesPlus**) across 4 adapter families (16 Playwright browser stores, 12 WooCommerce, 6 Shopify, 1 Hobbyall).
- **Cross-store title matching & accessory filtering:** Normalizes title, region, and edition noise (`matches.local.json` overrides supported without re-scraping) while filtering out consoles, Joy-Cons, cases, amiibo, digital codes, and other-console games.
- **Game Detail Drawer & multi-store price history:** Opens an accessible `<dialog>` drawer with a zero-dependency vanilla SVG multi-store price chart, all-time low tracking, and per-store offer comparison (stock status, condition, region, and import indicators).
- **Browser-local Watchlist (Public) & Target Alerts (Local):** Public visitors save watched games and target prices in `localStorage` with **Export / Import JSON** portability; local and admin mode persists to `watchlist.local.json` with tab-title hit counts and Windows notifications.
- **Today's Best Drops spotlight & FX-aware Movers:** Surfaces top in-stock price drops since the previous run and flags synchronized currency shifts (`fx_suspect`) across non-INR stores so exchange-rate moves are not mistaken for retailer sales.
- **Mobile-first, WCAG 2.2 AA interface:** Built with semantic HTML, native ES modules, and vanilla CSS featuring keyboard shortcuts (`/` to search, skip-to-listings link), responsive card layouts, and zero frontend build steps.
- **Automated 6h cloud scraping + GPG-encrypted OCI backups at ₹0/month:** Runs on a single Oracle Always Free ARM64 VM (`systemd` timers every 6 hours in `Asia/Kolkata`, Caddy TLS, and AES-256 GPG-encrypted `VACUUM INTO` snapshots pushed to an OCI write-only PAR).

---

## Architecture

```mermaid
flowchart LR
    Pub["Public Browser\n(Read-Only + LocalStorage)"] -->|HTTPS| Caddy
    Adm["Admin Browser\n(/admin/ Basic Auth)"] -->|HTTPS| Caddy

    Caddy["Caddy Proxy\n(TLS, Strict CSP, X-Tracker-Admin)"] --> App

    subgraph Web["Web Process (No Playwright Import)"]
        App["FastAPI + CloudGuard\n(Host/Origin/Admin Boundary)"] --> Cache["Run-Keyed ReadCache\n(Weak ETags + 304)"]
        Cache --> DB
    end

    DB[("SQLite (WAL)\n+ Durable run_event")]
    Workers["Isolated Worker Subprocesses\n(collect, covers, fx, probe, inspect)"] -->|Write Prices & Events| DB
    App -.->|Spawns & Reaps| Workers

    Workers --> S["Shopify Adapter"]
    Workers --> W["WooCommerce Adapter"]
    Workers --> H["Hobbyall Adapter"]
    Workers --> P["Playwright Chrome\n(Stealth + Profiles)"]
```

---

## Engineering Highlights

- **Strict process-isolation boundary:** The FastAPI dashboard never imports `playwright` or `switch_tracker.adapters` — enforced mechanically in a fresh subprocess by [`tests/test_import_boundary.py`](tests/test_import_boundary.py). Heavy scraping, FX refreshes, cover enrichment, and interactive selector inspection run in isolated worker subprocesses tracked via `run`, `run_store`, and durable `run_event` SSE streams.
- **O(1) SQLite query design & bare-column `MIN()` invariant:** [`queries.py`](src/switch_tracker/web/queries.py) avoids superlinear window-function scans over growing history by resolving each listing's latest observation with an indexed `ORDER BY captured_at DESC, id DESC LIMIT 1` seek, and relies on SQLite's documented single-`MIN()` bare-column rule to resolve each game's cheapest buyable offer, store, and URL in one pass with server-side filtering, sorting, and pagination.
- **Fail-closed security & cache isolation:** Pure ASGI [`CloudGuard`](src/switch_tracker/web/guard.py) (and `LocalOnly` in local mode) validates `Host`, `Origin`, and `Sec-Fetch-Site` before routing or compression, verifies `X-Tracker-Admin` via `hmac.compare_digest`, blocks non-public routes with `404`, isolates `/api/health` diagnostic details from public [`ReadCache`](src/switch_tracker/web/cache.py) keys (`private:` prefix), and pairs with `iptables` egress rules blocking cloud metadata (`169.254.0.0/16`) and private networks for the `tracker` service user.
- **Zero-bundler ES modules under strict CSP:** Jinja-rendered HTML, native `<script type="module">` modules, and inline vanilla SVG charts run cleanly under Caddy's strict `Content-Security-Policy` (`default-src 'self'`), backed by `RevalidatingStaticFiles` (`Cache-Control: no-cache` ETag checks) so static ES submodule imports never skew across upgrades.
- **1,002 automated tests on x64 & ARM64 CI:** GitHub Actions verifies the full `pytest` suite — including deterministic Playwright Chromium desktop and mobile UI smoke tests in [`tests/test_browser_smoke.py`](tests/test_browser_smoke.py) — alongside `ruff` lint/format checks and strict `mypy` on both `ubuntu-latest` and `ubuntu-24.04-arm`.

---

## Tech Stack

| Layer | Technology | Why |
|---|---|---|
| **Web & API** | Python 3.12, FastAPI, Jinja2, Uvicorn | Typed async/sync endpoints, server-rendered shell, SSE-safe GZip + ASGI request guards |
| **Frontend** | Vanilla ES Modules, CSS, SVG | Zero bundler/node toolchain, strict-CSP safe, accessible `<dialog>` drawer & responsive layout |
| **Storage & Cache** | SQLite (`WAL`), Run-Keyed `ReadCache` | Zero-ops single-file persistence, concurrent reads during writes, O(1) versioned ETag/`304` caching |
| **Scraping Workers** | `httpx`, Playwright + `playwright-stealth` | Fast JSON feed adapters (Shopify/WooCommerce/Hobbyall) + stealth Chromium for JS/bot-walled stores |
| **Cloud & Ops** | Caddy, `systemd`, `iptables`, GPG, OCI | Automatic HTTPS + Basic Auth, 6h timers, egress firewalling, and encrypted `VACUUM INTO` backups |
| **Tooling & QA** | `uv`, `pytest` (`xdist`), Playwright, `ruff`, `mypy` | Reproducible envs, 1,002 parallel tests, real-browser desktop/mobile smoke checks, strict typing |

---

## Quick Start

### Local Setup

**Prerequisites:** Python 3.12+ and [`uv`](https://docs.astral.sh/uv/) (on Windows, `START.bat` bootstraps `uv`, Python, dependencies, and Chromium automatically).

```bash
# 1. Install dependencies (including dev/test tools)
uv sync --all-groups

# 2. Install Playwright Chromium for browser-backed stores
uv run playwright install chromium

# 3. Launch the dashboard at http://127.0.0.1:4173
uv run python -m switch_tracker
```

> **Windows:** Unblock and double-click `START.bat` (keep the folder outside OneDrive so sync locking never touches SQLite). You can also schedule daily runs (`START.bat schedule --at 07:30`), regroup aliases (`START.bat match`), repair changed store selectors (`START.bat inspect <store_id>`), or package a standalone folder with `BUILD-EXE.bat`.

### Testing & Quality Checks

```bash
uv run pytest                        # 1,002 tests in parallel (includes Playwright UI smoke suite)
uv run ruff check .                  # Lint checks
uv run ruff format --check src tests # Formatting check
uv run mypy                          # Strict type checking
```

### Cloud Deployment & Deep-Dive Docs

- **[`deploy/cloud/README.md`](deploy/cloud/README.md)** — Production single-VM Linux runbook (`systemd`, Caddy, `CloudGuard`, `iptables` egress rules, OCI encrypted backups, and quarterly restore drills).
- **[`docs/walkthrough.md`](docs/walkthrough.md)** — Full architecture and codebase walkthrough.
- **[`docs/troubleshooting.md`](docs/troubleshooting.md)** — Store validation, scraper diagnostics, and selector recovery guide.

---

## Data Directory & Privacy

Runtime state lives outside the repository under `%LOCALAPPDATA%\switch-tracker\` on Windows or `$XDG_DATA_HOME/switch-tracker` (`~/.local/share/switch-tracker`) on Linux/macOS (override anytime with `TRACKER_DATA_DIR`).

| Path | Purpose |
|---|---|
| `tracker.db` | SQLite (`WAL`) database storing games, listings, `price_point` history, runs, and FX rates |
| `*.local.json` | Optional local overrides (`stores.local.json`, `profiles.local.json`, `matches.local.json`, `watchlist.local.json`) |
| `settings.json` | Local dashboard settings (`port`, `collect_on_launch`, `headful`) |
| `titledb_covers.json` | Cached Nintendo TitleDB box-art metadata used during cover enrichment |
| `backups/` & `diagnostics/` | Rolling `VACUUM INTO` database backups (newest 7 kept locally) and zero-result scrape page dumps |

**Privacy note:** The public dashboard performs **zero user tracking** and stores **zero server-side PII**. Public watchlists stay strictly inside each visitor's own browser (`localStorage` with JSON export/import), and Caddy serves `X-Robots-Tag: noindex, nofollow`.
