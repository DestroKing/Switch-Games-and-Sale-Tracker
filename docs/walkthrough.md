# Switch Games & Sale Tracker — Engineering Deep-Dive & Interview Mastery Guide

> **Grounded in `main` (`8bdd0d8`)** · **Zero prior code knowledge assumed** · **Built for senior-level technical interviews**

---

## How to Use This Guide

**Switch Games & Sale Tracker** is a full-stack Python 3.12 + SQLite + FastAPI + Playwright + vanilla ES-module price-intelligence platform that monitors **36 configured online retailers (35 enabled)**—spanning Indian gaming shops and international importers—for physical Nintendo Switch and Switch 2 cartridges. It tracks historical prices, groups differently spelled listings across stores into canonical games, detects real price drops vs. foreign-exchange drift, and runs both as a **local-first Windows desktop app** and as a **hardened, public/admin cloud web service** on an ARM64 Linux VM.

Every module in this guide follows the same four-part structure so you can master both **first-principles computer science** and **every implementation detail in this repository**:

1. **Conceptual Primer** — Plain-English explanation of the underlying systems/web engineering concept.
2. **How Switch Tracker Implements It** — Architecture diagrams + exact files, functions, SQL, and invariants on `main`.
3. **Why This Design** — Tradeoffs made and popular alternatives deliberately rejected.
4. **Interview Checkpoint** — Realistic senior-level interview questions with crisp model answers.

### 30-Second Elevator Pitch

> *"I built a price-intelligence engine and web dashboard that tracks physical Nintendo Switch and Switch 2 cartridges across 35 Indian and import retailers. To keep the FastAPI dashboard fast and fault-isolated from 20-minute Playwright scrapes, I separated the app into a single multi-role executable that spawns isolated worker subprocesses communicating through SQLite in WAL mode, enforced by an AST/subprocess import-boundary test. On the read path, I replaced a superlinear window-function query with indexed correlated seeks and run-versioned HTTP ETag caching; on the write path, I built a dual-pool async scraper with a 4-layer extraction ladder and a deterministic cross-store entity matcher. It deploys both locally and on an Oracle ARM64 VM behind Caddy with fail-closed public/admin ASGI middleware, `systemd` sandboxing, `iptables` egress blocks, and AES-256 encrypted off-site backups."*

### Repository Map at a Glance

```text
src/switch_tracker/
├── __main__.py              Multi-role CLI & worker dispatcher (serve, collect, probe, fx, covers, inspect, …)
├── settings.py              Runtime config & fail-closed cloud mode validation
├── schedule.py              Windows Task Scheduler XML, safe Toast notifications, cloud timer/backup health
├── resources.py             importlib.resources asset loader + mtime-based cache-busting token
├── config/stores.py         36 configured stores (35 enabled: 16 Browser, 12 WooCommerce, 6 Shopify, 1 HobbyAll)
├── core/
│   ├── db.py                SQLite WAL schema, partial unique indexes, migrations, VACUUM INTO backups
│   ├── concurrency.py       bounded_gather() using asyncio.Semaphore
│   ├── parse.py             Price parser, regex-ordered product classifier, region/condition inference
│   ├── skus.py              Stable SKU extraction & duplicate-SKU mitigation
│   └── matcher.py           Deterministic cross-store title normalizer, rematch(), game_redirect
├── adapters/
│   ├── shopify.py / woocommerce.py / hobbyall.py   API feed adapters
│   └── browser/             Playwright adapter, 4-layer extract.py, logic.py, profiles.py, pagination.py
├── services/
│   ├── collect.py           Dual-pool async CollectService, transactional upsert, fault fencing
│   └── cover_fetch.py       TitleDB + SSRF-hardened OpenGraph box-art enricher
├── events/                  Durable run_event writer & reader for SSE streaming
└── web/
    ├── app.py               FastAPI factory, SseSafeGZipMiddleware, RevalidatingStaticFiles, lifespan
    ├── guard.py             Pure ASGI LocalOnly & CloudGuard (Host/Origin/Sec-Fetch-Site/X-Tracker-Admin)
    ├── cache.py             O(1) data_version(), weak ETag/304, LRU ReadCache
    ├── deps.py              Shared SQLite connection + threading.RLock (db_lock)
    ├── runs.py              RunLauncher, PidLock with Linux /proc start-time PID-reuse protection
    ├── queries.py           All dashboard SQL: indexed seeks, single-MIN() games(), movers(), facets()
    ├── routers/             pages.py, data.py, events.py (SSE), actions.py, watch.py
    ├── templates/index.html Server-rendered Jinja2 shell (zero inline scripts)
    └── static/js/           10 native ES modules (main, api, state, dom, catalog, drawer, watchlist, …)

deploy/cloud/                Caddyfile, systemd services/timers, GPG backup.sh, env templates
.github/workflows/tests.yml  Dual-arch CI matrix (ubuntu-latest x86_64 + ubuntu-24.04-arm ARM64)
```

---

## Module 1: Process Architecture, Multi-Role Entrypoint & IPC

### 1.1 Conceptual Primer

- **Processes vs. Threads (and Python's GIL):** A *thread* shares memory space inside one OS process; a *process* has its own isolated virtual address space, file descriptors, and Python interpreter. In CPython, the Global Interpreter Lock (GIL) allows only one thread to execute Python bytecode at a time—and worse, a memory leak, native C-extension crash, or hung headless browser inside a shared process can stall or kill the entire web server. Running heavy background jobs in **separate OS processes** gives true crash isolation and independent memory reclamation when the worker exits.
- **IPC (Inter-Process Communication):** When two processes don't share memory, they must coordinate through a shared boundary—such as sockets, a message broker (Redis/RabbitMQ), or a **durable database on disk**. Using a database table as the event log makes state survive process restarts and browser refreshes automatically.
- **PID Reuse & Stale Locks:** When a worker writes its Process ID (`PID`) to a lock file and crashes, the OS may later recycle that exact integer PID for a completely unrelated process (e.g., `cron` or `systemd`). Checking only *"does PID 1234 exist?"* can falsely conclude your worker is still alive forever. On Linux, `/proc/<pid>/stat` field 22 records the process's **start time in clock ticks since boot**—a `(pid, start_time)` tuple uniquely identifies a process instance.
- **`importlib.resources` vs. `__file__` / `sys._MEIPASS`:** Packaged desktop apps (like PyInstaller bundles) relocate static files. Reaching for `sys._MEIPASS` creates code paths that behave differently in dev vs. production. Python's standard `importlib.resources.files()` resolves bundled read-only data identically in both source checkouts and `onedir` frozen builds.

### 1.2 How Switch Tracker Implements It

The single most important architectural invariant in this repository is: **the dashboard process never scrapes and never imports Playwright.**

```text
                         ┌─────────────────────────────────────┐
                         │  Browser (Public or Admin)          │
                         └──────────┬──────────────▲───────────┘
                     HTTP / POST    │              │ HTML / JSON / SSE
                                    ▼              │
                         ┌─────────────────────────────────────┐
                         │  DASHBOARD PROCESS (serve)          │
                         │  FastAPI + Uvicorn (web/app.py)     │
                         │  - Never imports Playwright         │
                         │  - Spawns worker via RunLauncher    │
                         └────┬────────────┬──────────────▲────┘
                 spawns child │            │ writes       │ reads
                 subprocess   │            │ run row      │ run_event /
                              ▼            ▼              │ price_point
             ┌─────────────────────────┐  ┌───────────────────────────┐
             │  WORKER PROCESS         │  │  SQLite (tracker.db)      │
             │  collect / probe / fx / │─►│  WAL mode + busy_timeout  │
             │  covers / inspect       │  │  idx_run_active (unique)  │
             └─────────────────────────┘  └───────────────────────────┘
               writes run.lock (PID + /proc start_time)
```

1. **Multi-Role Entrypoint (`src/switch_tracker/__main__.py`):**
   - One CLI/executable acts as **every** role via `argv[1]`: `serve` (default), five background workers (`WORKERS = ("collect", "probe", "fx", "covers", "inspect")`), plus CLI utilities (`spike`, `match`, `collect-now`, `schedule`).
   - **Lazy branch-local imports:** In `_run_worker()` and `_dispatch()`, worker modules (`collect_worker`, `probe_worker`, `cover_fetch`, `inspect`) are imported *inside* their respective `if` branches—never at module top level. `tests/test_import_boundary.py` spawns a fresh subprocess, imports `switch_tracker.web.app`, and asserts that neither `playwright` nor any retailer adapter appears in `sys.modules`.
   - **Windows frozen-build safety:** `main()` calls `multiprocessing.freeze_support()` first (preventing recursive fork bombs on Windows), redirects `None` stdout/stderr in `--windowed` builds to `paths.data_dir() / "windowed.log"`, and uses Win32 `GetConsoleProcessList` (`_owns_its_console()`) so double-clicking the `.exe` pauses on error instead of vanishing in 50 ms.

2. **Three-Layer Single-Run Concurrency Guard (`src/switch_tracker/web/runs.py`):**
   - `RunLauncher.start(kind, *extra)` prevents overlapping runs through three independent layers:
     1. **Application check:** `reap_stale()` cleans up any dead worker's orphan run, then `active()` checks `SELECT id FROM run WHERE finished_at IS NULL`.
     2. **Database invariant:** A partial unique index `idx_run_active ON run((1)) WHERE finished_at IS NULL` in `core/db.py` catches simultaneous races atomically—raising `sqlite3.IntegrityError`, which `RunLauncher.start()` converts to `RunAlreadyActive` → HTTP `409 Conflict`.
     3. **OS-level `PidLock` (`run.lock`):** Stores `"{pid} {start_time}"` on Linux (via `/proc/{pid}/stat` field 22 in `_start_time()`) and `{pid}` on Windows (checked via `tasklist /FI "PID eq ..."`) plus POSIX `os.waitpid(pid, os.WNOHANG)` zombie reaping before `os.kill(pid, 0)`.
   - **Secret scrubbing on spawn:** In `_default_spawn()`, when `settings.is_cloud()` is true, `TRACKER_ADMIN_TOKEN` is explicitly stripped from the worker's `env` dict. Even if a scraped store somehow achieved RCE inside Chromium, the admin secret is not in the worker's environment.
   - **Fail-closed configuration (`src/switch_tracker/settings.py`):** `mode()` raises `RuntimeError` if `TRACKER_MODE` is an unrecognized value OR if cloud variables (`TRACKER_PUBLIC_HOST`, `TRACKER_ADMIN_TOKEN`) are present while not in `cloud` mode. `cloud_config()` rejects any admin token shorter than 32 characters or with fewer than 10 distinct characters.

3. **Asset Loading (`src/switch_tracker/resources.py`):**
   - `templates_dir()` and `static_dir()` resolve via `importlib.resources.files()`.
   - `asset_version()` (`@cache`) returns the hex integer of the newest `st_mtime` across `static/` to bust browser caches on upgrades (`app.css?v=...`, `main.js?v=...`) without hashing every file on startup.

### 1.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Subprocess workers + SQLite** | Celery + Redis / RabbitMQ | This is a single-host system running at most one collection at a time. Adding a broker and separate worker daemon triples operational complexity and RAM usage for zero throughput gain. |
| **Single multi-role executable** | Separate `api` and `scraper` services/containers | Ships as one `.venv` on Linux or one PyInstaller folder on Windows; `worker_command()` simply re-invokes `sys.executable` with a different subcommand. |
| **HTTP 409 on active run** | Job queue | Two queued scrapes of 35 stores back-to-back waste 40 minutes and hammer small Indian retailers. Rejecting overlapping starts with `409` is honest and predictable. |
| **Subprocess import-boundary test** | Code review discipline | Discipline erodes over time; a CI test checking `sys.modules` makes accidentally importing Playwright into FastAPI impossible to merge. |

### 1.4 Interview Checkpoint

**Q1: Why not just run Playwright scrapes inside FastAPI `BackgroundTasks`?**
> **Model Answer:** FastAPI `BackgroundTasks` run in the same Python process (either on the event loop or in the Starlette threadpool). A 20-minute Playwright scrape holding Chromium processes and large DOMs can leak memory, saturate the event loop, or crash the web server. Worse, if the server restarts or deploys, the job dies silently, and `test_import_boundary.py` forbids importing Playwright into the web process at all. Spawning an isolated subprocess via `RunLauncher` decouples availability from scraping: closing the browser tab or restarting Uvicorn doesn't kill the worker, and the worker's memory is 100% reclaimed by the OS on exit.

**Q2: How do you prevent a crashed worker from permanently wedging the app into thinking a run is still active?**
> **Model Answer:** `RunLauncher.reap_stale()` runs both during FastAPI's `_lifespan` startup hook and at the start of every `RunLauncher.start()`. It checks `PidLock.holder_alive()`, which reaps zombies via `os.waitpid(..., WNOHANG)`, probes liveness (`os.kill(pid, 0)` on POSIX or `tasklist` on Windows), and on Linux compares the current `/proc/<pid>/stat` start time against the start time recorded in `run.lock` to defeat PID reuse. If the worker is gone, `reap_stale()` releases the lock, stamps `run.finished_at`, and appends a `run_finished` event explaining the interruption.

**Q3: What stops two simultaneous `POST /actions/collect` requests from racing past `if self.active() is not None`?**
> **Model Answer:** Two defenses. Inside one dashboard process, `RunLauncher` wraps the check-and-insert in `self._db_lock` (`threading.RLock`). Across processes (e.g., the dashboard and a `systemd` timer running `collect-now` simultaneously), SQLite enforces a partial unique index `CREATE UNIQUE INDEX idx_run_active ON run((1)) WHERE finished_at IS NULL`. The second `INSERT INTO run` atomically raises `sqlite3.IntegrityError`, which `RunLauncher.start()` catches and translates into `RunAlreadyActive` (HTTP `409`).

**Q4: Why does `_default_spawn` strip `TRACKER_ADMIN_TOKEN` from worker processes in cloud mode?**
> **Model Answer:** Principle of least privilege. Workers execute untrusted third-party JavaScript inside Chromium across 16+ external websites. They write directly to SQLite and never need to authenticate to the admin HTTP endpoint. Stripping `TRACKER_ADMIN_TOKEN` from the child's environment guarantees that a browser sandbox escape or diagnostic dump cannot leak the admin bearer token.

---

## Module 2: SQLite Storage Engine, Schema Design & Query Optimization

### 2.1 Conceptual Primer

- **SQLite WAL (Write-Ahead Logging) Mode:** In default rollback-journal mode, a writer locks the entire database and blocks readers. In `PRAGMA journal_mode = WAL`, writes append to a separate `-wal` file while readers continue reading a consistent snapshot from the main `.db` file (coordinated via a shared-memory `-shm` index). Paired with `PRAGMA busy_timeout = 5000`, transient writer-vs-writer contention waits up to 5 seconds instead of throwing `OperationalError: database is locked`.
- **Online Backups (`VACUUM INTO` vs. `cp`):** Copying a live WAL-mode `tracker.db` with `cp` can produce a torn/corrupt file and miss committed transactions still sitting in `tracker.db-wal`. SQLite's `VACUUM INTO ?` reads a single transactionally consistent snapshot and writes a compacted, standalone database file without blocking concurrent readers.
- **SQLite `threadsafety=3` vs. Python Cursor Lifecycles:** SQLite compiled in `SERIALIZED` mode (`sqlite3.threadsafety == 3`) uses an internal mutex to protect individual C API calls—so C memory won't corrupt. However, it does **not** isolate multi-statement or cursor-fetch lifecycles when multiple Python threads share one `sqlite3.Connection` object (e.g., FastAPI's sync endpoint threadpool + SSE `asyncio.to_thread`). Serializing access with an explicit Python `threading.RLock` prevents interleaved cursor/transaction races.
- **B-Tree Composite & Partial Indexes:** A composite index on `(listing_id, captured_at DESC)` lets SQLite find a listing's latest price in $O(\log N)$ via a single B-tree seek instead of scanning and sorting millions of historical rows. A **partial index** (`WHERE status = 'ok'` or `WHERE finished_at IS NULL`) indexes only the tiny subset of rows that match a predicate, keeping index size minimal and enabling constraints like "at most one active row."
- **SQLite's Bare-Column Aggregate Rule:** In standard SQL, selecting a non-grouped column alongside `MIN()` is an error. In SQLite, it is a documented feature: in a `GROUP BY` query containing **exact one** `MIN()` or `MAX()`, all other unaggregated columns (`l.url`, `s.name`, `l.region`) are guaranteed to come from the exact row that produced that `MIN()`. Adding a second `MIN()`/`MAX()` silently voids this guarantee.

### 2.2 How Switch Tracker Implements It

#### Entity-Relationship Schema (`src/switch_tracker/core/db.py`)

```mermaid
erDiagram
    store ||--o{ listing : "sells"
    game ||--o{ listing : "groups"
    listing ||--o{ price_point : "has history (append-only)"
    run ||--o{ price_point : "captured in"
    run ||--o{ run_store : "records per-store status"
    store ||--o{ run_store : "evaluated in"
    run ||--o{ run_event : "streams progress"
    fx_rate {
        TEXT base PK
        TEXT quote PK
        TEXT rate_date PK
        REAL rate
    }
    game_redirect {
        TEXT old_title PK
        TEXT platform PK
        TEXT new_title
    }
```

Key schema invariants in `core/db.py`:
- **Connection configuration (`connect()`):** Sets `isolation_level=None` (explicit transaction control), `check_same_thread=False` (guarded by `assert_threadsafe()` requiring `sqlite3.threadsafety >= 3`), `row_factory = sqlite3.Row`, `PRAGMA journal_mode = WAL`, `PRAGMA foreign_keys = ON`, and `PRAGMA busy_timeout = 5000`.
- **Idempotent migrations (`_migrate()`):** Inspects `PRAGMA table_info(...)` before issuing `ALTER TABLE` (used for `listing.condition` and `game.cover_url`), making upgrades safe to re-run on any existing database.
- **Purpose-built indexes:**
  - `idx_pp_listing_time ON price_point(listing_id, captured_at DESC)` — powers $O(\log N)$ latest/previous price seeks.
  - `idx_run_active ON run((1)) WHERE finished_at IS NULL` — authoritative single-active-run lock.
  - `idx_run_store_ok ON run_store(store_id, run_id) WHERE status = 'ok'` — fast delisting detection.
  - `idx_run_store_store_run ON run_store(store_id, run_id DESC)` — fast fleet health & stale-store checks.
  - `idx_listing_store_url ON listing(store_id, url, region)` — keeps mutable-SKU URL deduplication $O(N \log N)$ instead of $O(N^2)$.
- **Local rolling backups (`backup()`):** Runs `VACUUM INTO ?` named `tracker-run{run_id:06d}-{timestamp}.db` and retains the newest `BACKUPS_KEPT = 7`.

#### High-Performance Dashboard Queries (`src/switch_tracker/web/queries.py`)

1. **Killing the $O(H \log H)$ Window-Function Bottleneck (`_NTH_LATEST_ID`):**
   - Previously, finding each listing's newest price used a window function (`ROW_NUMBER() OVER (PARTITION BY listing_id ORDER BY captured_at DESC)`) across the entire `price_point` table. At 5,000 listings/run, latency degraded superlinearly from **1.1s (3 months) → 5.3s (1 year) → 39.6s (3 years)**.
   - Replaced with a correlated index seek:
     ```sql
     SELECT pp.id FROM price_point pp
     WHERE pp.listing_id = l.id
     ORDER BY pp.captured_at DESC, pp.id DESC
     LIMIT 1 OFFSET {n}
     ```
     `n=0` is `_LATEST_ID`, `n=1` is `_PREVIOUS_ID`. The `pp.id DESC` tie-breaker guarantees deterministic "later insert wins" when two runs occur within the same second. Query time stays flat at **~15 ms** regardless of history depth. `tests/test_queries.py` keeps a frozen copy of the old window-function SQL as a **differential oracle** to prove row-for-row equivalence.

2. **"Buyable Now" Data-Quality Invariant (`_IN_STOCK`):**
   A listing counts as buyable (`in_stock = 1`) **only** when four conditions hold simultaneously:
   - `latest.in_stock = 1` (store reported it in stock)
   - `s.enabled = 1` (store is currently enabled)
   - `_STILL_LISTED`: `latest.run_id >= MAX(rs.run_id WHERE status = 'ok')` — no later *fully successful* run of that store proved the product was delisted (partial/failed runs don't delist items).
   - `_FRESH`: the store's latest `'ok'` run (or the listing's `captured_at`) is within `STALE_AFTER_DAYS = 3` days.

3. **Single-Pass Best Offer & Post-`LIMIT` Enrichment (`games()`):**
   - Groups by `(g.canonical_title, l.platform)` (intentionally aggregating across regions so Indian listings compare directly against imports).
   - Computes `MIN(_BEST_RANK)` where `_BEST_RANK = (1 - _IN_STOCK) * 1e9 + latest.inr_price`. In-stock offers always rank ahead of out-of-stock offers, and SQLite's bare-column rule pulls `best_url`, `best_store`, `best_region`, and `best_condition` from that exact winning row in one pass.
   - **Post-`LIMIT` enrichment:** `_IMAGE_URL` (`COALESCE(_GAME_COVER_URL, _LISTING_IMAGE_URL)`), `lowest_ever`, `highest_ever`, and `runs_seen` are evaluated **only on the outer paginated `page` subquery (≤ 100 rows)**—never on the full catalog or during `COUNT(*)`.
   - **`at_lowest` truth invariant:** A game is marked `at_lowest = True` only if `runs_seen >= 2`, `best_in_stock` is true, `best_price <= lowest_ever`, **and** `highest_ever > lowest_ever` (preventing flat-price items that never changed from falsely wearing a "lowest ever" badge).

4. **FX-Drift Detection (`movers()`):**
   - Ignores noise under `MIN_CHANGE_PCT = 1.0%`.
   - Clusters movements by `f"{currency}:{pct:.1f}"`. If `>= FX_CLUSTER_THRESHOLD` (8) listings in the same currency move by the exact same rounded percentage, they are flagged `fx_suspect = True` so a USD/INR exchange-rate wobble doesn't masquerade as a store-wide sale.

5. **SQL Injection Defense:**
   - Every user filter value is bound with `?` placeholders (including dynamic `IN (?, ?, ...)` clauses and `_escape_like()` with `ESCAPE '\'` so searching `%` searches literally).
   - Column names and sort directions (`SORT_COLUMNS`, `GAME_SORT_COLUMNS`, `ASC`/`DESC`) are mapped strictly through explicit Python allowlists.

### 2.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **SQLite (WAL) + raw SQL** | PostgreSQL + SQLAlchemy ORM | Zero separate database server to administer or ship inside a Windows `.exe`; reads run in microseconds over in-process memory with zero network round-trips. Here, the SQL *is* the core business logic (correlated seeks, bare-column `MIN`, partial unique indexes)—an ORM would obscure the query plans and fight SQLite idioms. |
| **Append-only `price_point`** | Updating a `current_price` column in place | Price history and "lowest ever" analytics are the entire product. Never mutating historical points makes every analytical metric auditable and reproducible. |
| **Server-side SQL filtering & sorting** | Shipping all rows to JS and sorting client-side | Sorting a paginated slice of 100 rows in the browser silently returns the cheapest of those 100 instead of the cheapest across 5,000+ listings. |

### 2.4 Interview Checkpoint

**Q1: Why did you need `deps.db_lock` (`threading.RLock`) if you already asserted `sqlite3.threadsafety == 3` (SERIALIZED)?**
> **Model Answer:** SQLite's `SERIALIZED` mode only serializes individual C-level `sqlite3_*` calls so concurrent threads don't corrupt C structs. In Python, a single FastAPI request might execute a query, iterate/fetch rows from a cursor, or hold a multi-statement sequence while another FastAPI threadpool worker (or the SSE `asyncio.to_thread` tailer) executes on the exact same `sqlite3.Connection` object. Interleaving Python cursor lifecycles on one connection causes subtle race conditions and unexpected `InterfaceError`/`OperationalError` failures under concurrent load. Wrapping all dashboard DB access in `deps.db_lock` eliminates that entire class of concurrency bugs at negligible cost (reads are ~1–15 ms and fronted by `ReadCache`).

**Q2: Explain how you sped up the main catalog query from ~40 seconds to ~15 ms as price history grew.**
> **Model Answer:** The original query used a `ROW_NUMBER()` window function over the entire `price_point` table to rank every historical row per listing and filter `rn = 1`. That forced a full table scan and external sort scaling superlinearly with total history ($O(H \log H)$). I replaced it with a correlated scalar subquery (`ORDER BY captured_at DESC, id DESC LIMIT 1 OFFSET 0`) backed by the composite index `idx_pp_listing_time(listing_id, captured_at DESC)`. SQLite now performs one $O(\log H)$ B-tree seek per listing, making query latency independent of history length. I kept the old query as a frozen oracle in `tests/test_queries.py` to guarantee identical output.

**Q3: How do you distinguish a genuinely out-of-stock listing from one that a retailer silently deleted—without falsely delisting items when a scrape fails?**
> **Model Answer:** Every scrape records a `run_store` row with `status` in `('ok', 'partial', 'failed', 'skipped')`. The `_STILL_LISTED` predicate checks `latest.run_id >= MAX(run_id WHERE status = 'ok')`. If a store finishes a *fully successful* `'ok'` run and a listing wasn't seen, its `latest.run_id` falls behind the store's latest `'ok'` `run_id` and it is treated as delisted (`in_stock = 0`). If a run was `'partial'` or `'failed'`, it does *not* advance the `'ok'` watermark, so existing listings are not falsely marked unavailable. Additionally, `_FRESH` marks a store's offers stale if its last `'ok'` run is older than `STALE_AFTER_DAYS` (3 days).

**Q4: Why is `VACUUM INTO` required for backing up this SQLite database?**
> **Model Answer:** In WAL mode, committed writes live in `tracker.db-wal` until checkpointed. A plain filesystem copy of `tracker.db` misses uncheckpointed data and risks copying mid-write pages, yielding a corrupt backup. `VACUUM INTO` uses SQLite's MVCC snapshot mechanism to read a consistent point-in-time view—including WAL pages—and writes a compacted, self-contained database file while the dashboard continues serving reads uninterrupted.

---

## Module 3: Async Scraping Engine, Browser Automation & Resilience

### 3.1 Conceptual Primer

- **`asyncio` Event Loop & `Semaphore`:** Network I/O spends 99% of its time waiting on sockets. Python's `asyncio` runs thousands of coroutines cooperatively on a single thread, switching tasks at every `await`. However, firing 35 scrapes simultaneously with bare `asyncio.gather()` would launch 16 Chromium instances at once and OOM a VM. An `asyncio.Semaphore(limit)` caps in-flight tasks to `limit` while preserving input ordering.
- **Cooperative Time Budgets vs. Hard Deadlines:** `asyncio.wait_for(coro, timeout=...)` cancels a stuck task abruptly, discarding everything it collected. A *cooperative time budget* checks elapsed time between pages and stops gracefully, returning a `Partial` result with all data fetched so far—while the outer `wait_for` acts as a hard backstop against genuinely wedged sockets.
- **Extraction Resilience (DOM Fragility):** CSS class names on modern React/Next.js storefronts (like Flipkart) are build-hashed and rotate without warning. Structured metadata emitted for SEO (`application/ld+json` JSON-LD) and client-side hydration payloads (`__INITIAL_STATE__`) are far more stable than CSS selectors.
- **SSRF (Server-Side Request Forgery):** Whenever a server fetches a URL derived from external data (like scraping OpenGraph tags from store product links), a malicious or misconfigured redirect (`302 -> http://169.254.169.254/latest/meta-data/` or `http://127.0.0.1:4173/...`) could trick the server into accessing internal metadata or localhost services. Safe server-side fetching requires validating the resolved IP address of **every redirect hop** manually (`follow_redirects=False`), rejecting private, loopback, link-local, and multicast ranges across both IPv4 and IPv6 (including IPv4-mapped IPv6 addresses).

### 3.2 How Switch Tracker Implements It

The store catalog (`config/stores.py`) configures **36 stores (35 enabled)**: **16 Browser**, **12 WooCommerce**, **6 Shopify**, and **1 HobbyAll** (custom API).

```text
CollectService.run()
  ├── 1. Sync store table & refresh FX rates ONCE (consistent rate for whole run)
  ├── 2. Run two bounded pools in parallel via asyncio.gather():
  │      ├── HTTP Pool:    bounded_gather(http_stores,    limit=8, deadline=360s)
  │      └── Browser Pool: bounded_gather(browser_stores, limit=4, deadline=1500s)
  │           └── Each store fenced in try/except -> Ok | Partial(reason) | Failed(reason)
  │               └── _persist(): single SQLite transaction (BEGIN...COMMIT/ROLLBACK)
  ├── 3. matcher.rematch() across all listings
  ├── 4. UPDATE run SET finished_at = now()
  ├── 5. db.backup() via VACUUM INTO (after finished_at, before run_finished event)
  └── 6. events.run_finished()
```

1. **Dual-Pool Concurrency (`core/concurrency.py` & `services/collect.py`):**
   - `bounded_gather()` wraps each task in `async with asyncio.Semaphore(limit):` and preserves input order (critical because Play-Asia—the largest ~139-page catalog—is listed first in the browser pool so it claims a slot immediately instead of tail-lagging the entire run).
   - **Explicit algebraic outcomes (`core/models.py`):** Every adapter returns `Ok(listings)`, `Partial(listings, reason)`, or `Failed(reason)`—never an empty list on error.
   - **Polite per-host throttling (`core/http.py`):** Serializes HTTP requests per host with a courteous delay so small independent Indian shops are never hammered.
   - **Transactional upsert with mutable-SKU & cover protection (`CollectService._persist()`):**
     - Rejects non-`http(s)` URLs (`_is_web_url`) so a hostile store can never inject a `javascript:` link.
     - Handles merchants that rename SKUs (e.g., Nekavo, NiStore): if `(store_id, sku)` is unseen, looks up an unclaimed listing matching `(store_id, url, region, platform, condition)` via `idx_listing_store_url` and updates its `sku` in place—preserving continuous price history.
     - Backfills missing `image_url` without ever wiping an existing cover: `image_url = COALESCE(NULLIF(TRIM(excluded.image_url), ''), listing.image_url)`.

2. **Browser Adapter & 4-Layer Extraction Ladder (`adapters/browser/`):**
   - **`extract.py` (hardest-to-break first):**
     1. **JSON-LD** (`<script type="application/ld+json">`, flattened via `_walk()`).
     2. **Embedded hydration state** (Flipkart's `__INITIAL_STATE__`, searched by object shape rather than brittle nested path).
     3. **CSS selectors** from declarative `StoreProfile` in `profiles.py` (~25 fields: `card`, `title`, `price`, `link`, `scroll_passes`, `cookies`, `default_region`, `default_condition`, `condition_from_context`, `time_budget_s`, `max_pages`).
     4. **Regex text fallback** (`first_rupee_price()`).
   - **Verified click pagination (`logic.py`):** `_click_next()` computes `_results_fingerprint()` (card count + first 5 `href`/text snippets) before and after clicking, polling `_advanced()` up to `advance_timeout_ms`. A click that hits a footer link or no-ops never fakes a page turn.
   - **Productivity stopping (`pagination.py`):** `ProductivityTracker` stops a walk when `< 15%` of cards are new for 4 consecutive pages (handling infinite "related products" padding).
   - **Store-specific resilience:**
     - **Flipkart struck-page recovery (`adapter.py`):** When Flipkart throttles a session with a self-redirect loop (`ERR_TOO_MANY_REDIRECTS`), the adapter closes the tab, waits `_REDIRECT_LOOP_BACKOFF_S` (8s), retries once in a fresh tab, skips and continues (up to `_MAX_NAV_FAILURES = 3` consecutive), and runs a second recovery pass over skipped pages at the end.
     - **Amazon.in rush-hour interstitial (`logic.py`):** `detect_amazon_traffic_interstitial()` checks for 503 traffic-piling-up copy—*context-gated* by `has_results=False` so a real game titled "Rush Hour" never false-positives—and raises `_StoreBlocked` to abort immediately instead of burning the 25-minute budget.
     - **Play HQ infinite scroll (`profiles.py`):** Configures `scroll_passes=6`, `scroll_settle_ms=800`, and `next_page=("button:has-text('Load more')",)` to pull all lazy-loaded batches.
     - **Fail-open URL filtering (`rejects_url`):** Drops non-product URLs only on positive substring matches, never a fail-closed regex that could accidentally wipe an entire store.

3. **SSRF-Hardened Box-Art Enricher (`services/cover_fetch.py`):**
   - First matches missing covers offline against Nintendo's **TitleDB** (`US.en.json`) using normalized keys, UK→US spelling maps, contextual Roman numeral normalization, and sequel-safe prefix fallbacks (`_SEQUEL_TOKENS` ensures *"Metroid Prime 4 Beyond"* never falls back to *"Metroid Prime"*).
   - For remaining misses, `_fetch_og()` fetches store OpenGraph `<meta property="og:image">` tags (skipping `_BOT_WALLED_HOSTS` like Amazon/Flipkart/Play-Asia) with `follow_redirects=False`, manual hop-by-hop `_is_safe_public_url()` DNS+IP validation (up to `OG_MAX_REDIRECTS = 5`), strict `text/html` Content-Type check, and a `256 KB` streaming byte cap (`OG_MAX_BYTES`).

### 3.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Playwright (Chromium)** | Selenium / BeautifulSoup | Modern Indian storefronts (Next.js/React SPAs) render prices client-side after JS hydration; Playwright has native async Python APIs, isolated `BrowserContext`s, cookie injection before navigation, and fast auto-waiting. |
| **Data-driven `StoreProfile`** | 16 store-specific Python subclasses | 95% of store differences are declarative data (selectors, cookies, scroll passes, default condition). Only Flipkart has custom recovery/hydration code, keeping maintenance O(1). |
| **Separate HTTP & Browser pools** | One shared concurrency limit | An HTTP fetch uses ~1 MB RAM; a Chromium context uses ~150–300 MB. Separate pools (8 HTTP / 4 Browser) maximize throughput without OOMing a 12 GB VM. |

### 3.4 Interview Checkpoint

**Q1: Why does `CollectService` refresh FX rates once at the beginning of a run rather than per listing?**
> **Model Answer:** Two reasons: performance and consistency. Fetching rates once avoids redundant external calls to Frankfurter (ECB), and converting every non-INR listing in a single run at one fixed rate ensures prices within a run are apples-to-apples comparable rather than drifting mid-run. If the FX API is down, `to_inr()` stores `NULL` rather than saving raw USD as INR—because a missing value is visible and recoverable, whereas a wrong number corrupts historical lows silently.

**Q2: Walk through how `_fetch_og()` in `cover_fetch.py` prevents SSRF attacks.**
> **Model Answer:** It disables automatic redirects (`follow_redirects=False`) and loops manually up to 5 hops. Before *every* hop, `_is_safe_public_url()` checks the scheme (`http`/`https`), resolves the hostname via `socket.getaddrinfo()` in a worker thread, maps IPv4-mapped IPv6 addresses to IPv4, and rejects any IP that is private, loopback, link-local (like AWS/OCI IMDS `169.254.169.254`), multicast, reserved, or not `is_global`. It also verifies `Content-Type` starts with `text/html` and caps streaming reads at 256 KB to prevent memory exhaustion.

**Q3: How do you know a browser click actually turned the page rather than clicking a useless element?**
> **Model Answer:** In `adapters/browser/logic.py`, `_click_next()` captures `_results_fingerprint()`—the count of matched product cards plus the `href`/text of the first 5 cards—before clicking. After the click, `_advanced()` polls until the fingerprint is non-empty and differs from `before`. We explicitly avoid checking `page.url` because clicking a footer link changes the URL while destroying the product grid, whereas the fingerprint proves real catalog progression.

**Q4: Why does `CollectService` put `db.backup()` *after* `UPDATE run SET finished_at` but *before* `events.run_finished()`?**
> **Model Answer:** If the backup ran *before* stamping `finished_at`, every restored backup would contain an unfinished run, making the dashboard think a scrape crashed and breaking the scheduler's "already collected today" check. Putting it *before* `events.run_finished()` ensures that if the backup fails (e.g., disk full), the warning event still streams to the live UI console before the SSE stream closes—without failing the already-saved collection.

---

## Module 4: Data Normalization, Classification & Cross-Store Entity Resolution

### 4.1 Conceptual Primer

- **Asymmetric Error Costs (Precision vs. Recall):** In a price tracker, errors are **not symmetric**:
  - A **false split** (showing *"Zelda: TOTK"* and *"The Legend of Zelda: Tears of the Kingdom"* as two rows) is visibly obvious and fixed in 10 seconds with a one-line alias.
  - A **false merge** (combining *"Mario Kart 8"* and *"Mario Kart 8 Deluxe"*, or *"Ben 10"* and *"Ben 10 Power Trip"*) silently mixes two different products' price histories, triggering bogus "lowest ever" badges and false watchlist alerts.
  - Therefore, the matcher is engineered to **optimize for precision and err toward splitting**.
- **Unicode Normalization (`NFKD`):** Storefronts mix accented characters (`Pokémon`), curly apostrophes (`Luigi’s` pasted from Word), and trademark symbols (`NSW2™`). `unicodedata.normalize("NFKD", ...)` decomposes accented characters into base ASCII letters plus combining diacritics, allowing ASCII encoding to fold `é → e` cleanly without deleting the letter.
- **Re-runnable Derived State:** Keeping raw source facts (`listing.raw_title`, `platform`, `region`) immutable while making derived entity grouping (`game`, `listing.game_id`) 100% recomputable from disk means every matcher improvement upgrades historical data immediately with zero re-scraping.

### 4.2 How Switch Tracker Implements It

#### 1. Price Parsing & Product Classification (`src/switch_tracker/core/parse.py`)

- **`parse_price()`** fixes three real Indian e-commerce traps that otherwise produce *plausible wrong numbers*:
  1. Removes currency markers (`₹`, `\brs\.?`, `\binr\b`) **before** extracting digits—otherwise the dot in `"Rs. 4499"` survived and became `0.4499`.
  2. Uses `_FIRST_NUMERIC` (`\d[\d.,]*`) so `"₹6,799.00 ₹6,999.00"` doesn't glue into `6799.006999`.
  3. Treats a comma with no dot (`"3,599"`) strictly as a thousands separator (`3599.0`, never `3.599`), while supporting European dot-thousands/comma-decimal (`"4.499,00"`). Returns `None` on failure, never `0`.
- **`classify()`** sorts every scraped item into `GAME`, `HARDWARE`, `ACCESSORY`, `DIGITAL`, or `SERVICE`:
  - **Exclusions run BEFORE platform detection** (so `"Nintendo Switch Pro Controller"` is rejected as `HARDWARE` even though it contains `"Switch"`).
  - **Title-only exclusions:** Store tags/categories are ignored for exclusions because retailers like ConsoleGarage tag every game `"SWITCH OLED"`.
  - **Context-sensitive rules:** `HARDWARE_HEAD` (`Joy-Con`) and `DIGITAL_HEAD` (`DLC`, unless preceded by `+` like `Game+DLC`) are checked only *before* the first `|` so marketing tails like `"Nintendo Switch Sports | Joy-Con Compatible"` survive. `_INCLUDES` strips parenthetical inclusions (`"(Includes Bayonetta Digital Code)"`, `"(Motion controller + Gamecard)"`), and `_COMPAT_MODELS` recognizes both `"Lite"` and `"OLED"` together as compatibility notes rather than a console.
  - **`platform_hint` applies last:** Only fills `SWITCH` when the title names no console at all, so a PS4/PS5 game on a mixed storefront is never misclassified.

#### 2. Cross-Store Entity Resolution (`src/switch_tracker/core/matcher.py`)

```text
Raw Title: "Warner Bros Interactive Entertainment Pokémon™ Legends: Z-A (Switch 2) | Free Delivery"
    │
    ▼ 1. Pipe-tail check: head names console + tail has no VARIANT_WORDS or digits -> drop tail
    │    "Warner Bros Interactive Entertainment Pokémon™ Legends: Z-A (Switch 2)"
    ▼ 2. NFKD fold + strip apostrophes/trademarks + normalise_title() + drop _STOPWORDS
    │    ["warner", "bros", "interactive", "entertainment", "pokemon", "legends", "z", "a"]
    ▼ 3. Strip unconditional _PUBLISHER_PREFIXES (longest-first, requiring >= 2 words left)
    │    "pokemon legends z a"
    ▼ 4. Cross-catalog confirmation in assign():
    │    - _CONFIRMED_PREFIXES (e.g. "sega", "capcom") stripped ONLY if rest exists in catalog
    │    - Word-order permutation merge ("fc 26 ea sports" == "ea sports fc 26"), except around "vs"
    │    - Apply user aliases from matches.local.json
    ▼ 5. rematch() writes game + listing.game_id + records unambiguous re-keys in game_redirect
```

- **Why single letters stay in `_STOPWORDS`:** Dropping `"a"` would collapse `"pokemon legends z a"` into `"pokemon legends z"`.
- **Self-healing watchlists (`game_redirect`):** When `rematch()` improves a key and all listings from an old key move unambiguously to one new key, it records `(old_title, platform) -> new_title` in `game_redirect`. `queries.watch_status()` follows redirects (with cycle detection) so saved watchlists never break when the matcher evolves.

### 4.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Deterministic normalization + data-confirmed rules + alias file** | Fuzzy Levenshtein / TF-IDF / LLM embeddings | Game titles differ by 1–2 tokens for completely different SKUs (*"Splatoon 2"* vs. *"Splatoon 3"*, *"Persona 5"* vs. *"Persona 5 Royal"*). Fuzzy thresholds inevitably create silent false merges; deterministic rules + `matches.local.json` give 100% predictability and zero runtime cost. |
| **Store `raw_title`, recompute `game` via `rematch()`** | Normalize at scrape time and discard raw title | Keeping `raw_title` immutable allows `switch-tracker match` to fix historical grouping bugs across thousands of listings in milliseconds without re-scraping. |

### 4.4 Interview Checkpoint

**Q1: Why didn't you use fuzzy string matching (e.g., Levenshtein distance or embeddings) to match games across stores?**
> **Model Answer:** Because in video game catalogs, edit distance of 1–2 characters or 1 word frequently separates completely different products—sequels (*"Pikmin 3"* vs *"Pikmin 4"*), editions (*"Hades"* vs *"Hades Deluxe"*), and spin-offs (*"Ben 10"* vs *"Ben 10 Power Trip"*). The error cost is deeply asymmetric: a false split is visible and fixed with one alias line, while a false merge silently corrupts price history and triggers false deal alerts. Instead, I use deterministic normalization, data-confirmed publisher prefix stripping (stripping *"Sega"* from *"Sega Sonic Forces"* only when *"Sonic Forces"* exists in the catalog), word-bag equivalence (excluding `"vs"` titles), and a `game_redirect` table so matcher improvements never orphan watchlists.

**Q2: How do you handle a publisher name like "Sega" or "Capcom" that Amazon prepends to titles, without breaking "Sega Genesis Classics"?**
> **Model Answer:** I split publisher prefixes into two lists in `core/matcher.py`: `_PUBLISHER_PREFIXES` (safe to strip unconditionally when ≥ 2 words remain, like `"warner bros interactive entertainment"`) and `_CONFIRMED_PREFIXES` (`"sega"`, `"capcom"`, `"atlus"`, etc.). A confirmed prefix is stripped only if the remaining key already exists for another listing on the same platform in the current catalog. So `"Sega Sonic Forces"` merges with `"Sonic Forces"`, while `"Sega Genesis Classics"` stays intact because no store sells `"Genesis Classics"`.

**Q3: Why does `core/parse.py` strip currency symbols *before* stripping non-numeric characters?**
> **Model Answer:** Because `.` is a valid numeric character (decimal point). If you strip non-numeric characters first, `"Rs. 4499"` becomes `".4499"`, which parses silently as ₹0.45—a plausible-looking number that corrupts lowest-ever records with no exception raised. Removing currency tokens (`₹`, `\brs\.?`, `\binr\b`) first eliminates that bug permanently.

**Q4: Why do classifier fixes require a re-collect, while matcher fixes apply immediately?**
> **Model Answer:** Classification runs at ingestion time to keep non-games (consoles, controllers, gift cards) out of the database entirely; anything already inserted stays until it ages out as delisted. Matching runs purely on stored `listing` columns (`raw_title`, `platform`, `region`) and rebuilds `game` and `listing.game_id` from scratch via `matcher.rematch()`, so matcher improvements retroactively clean up all existing history in milliseconds.

---

## Module 5: FastAPI Web Layer, Pure ASGI Middleware, HTTP Caching & SSE

### 5.1 Conceptual Primer

- **ASGI (`scope`, `receive`, `send`):** ASGI is Python's async web server interface (used by Uvicorn/Starlette/FastAPI). Every HTTP request or lifespan event passes through a chain of `async def __call__(scope, receive, send)` callables.
- **Pure ASGI Middleware vs. `BaseHTTPMiddleware`:** Starlette's convenience `BaseHTTPMiddleware` wraps responses in a background task and buffers streaming bodies, which can break or hang **Server-Sent Events (SSE)** and adds per-request overhead. Writing **pure ASGI middleware** (implementing `__call__(scope, receive, send)`) lets you inspect headers before routing and pass streaming responses straight through with zero buffering.
- **Middleware Wrapping Order (LIFO):** In Starlette/FastAPI, the **last** middleware added via `app.add_middleware()` wraps the **outside** of the onion and executes **first** on incoming requests.
- **HTTP Conditional Caching (`ETag` + `304`) & `GZip`:**
  - An `ETag` (`W/"<hash>"`) is a version fingerprint for a response. On subsequent requests, the browser sends `If-None-Match: W/"..."`. If unchanged, the server returns `304 Not Modified` with an empty body—saving both SQL execution and bandwidth.
  - `Cache-Control: public, max-age=60, stale-while-revalidate=300` lets browsers/proxies serve cached JSON for 60s and revalidate asynchronously for 5 minutes.
  - `GZipMiddleware` compresses responses ≥ 500 bytes, *but* gzip buffers chunks to fill its compression window—which **breaks SSE** by delaying real-time events. SSE routes must bypass gzip.
- **Server-Sent Events (SSE) vs. WebSockets:** SSE is standard HTTP/1.1 or HTTP/2 unidirectional server-to-client streaming (`Content-Type: text/event-stream`). Unlike WebSockets, it needs no protocol upgrade, works through any reverse proxy (with `X-Accel-Buffering: no`), and browsers automatically reconnect with `Last-Event-ID` (`id: <seq>`).

### 5.2 How Switch Tracker Implements It

```text
Incoming HTTP Request
  │
  ▼ 1. Outer Middleware: CloudGuard (cloud) or LocalOnly (local) [Pure ASGI]
  │    - Validates Host, Origin, Sec-Fetch-Site, X-Tracker-Admin
  │    - Rejects unauthorized traffic BEFORE compression or routing
  ▼ 2. Inner Middleware: SseSafeGZipMiddleware [Pure ASGI]
  │    - Bypasses GZip if path ends with /events or Accept includes text/event-stream
  │    - Otherwise GZips responses >= 500 bytes
  ▼ 3. FastAPI Router (pages / data / watch / actions / events)
       ├── /api/* reads ──► cache.cached_json()
       │     ├── data_version(conn) [O(1) SQL + UTC hour + blake2b]
       │     ├── If-None-Match == ETag? ──► 304 Not Modified (0 queries!)
       │     └── ReadCache.get_or_set() [LRU 256 entries, auto-cleared on version change]
       └── /api/runs/{id}/events ──► StreamingResponse (SSE)
             └── Polls run_event every 0.25s via asyncio.to_thread + deps.db_lock
```

1. **Middleware & Static Revalidation (`src/switch_tracker/web/app.py`):**
   - `create_app(port)` calls `db.assert_threadsafe()`, attaches `ReadCache()` to `app.state.read_cache`, adds `SseSafeGZipMiddleware` first, and adds `CloudGuard` or `LocalOnly` **second** (so security wraps the outside).
   - `RevalidatingStaticFiles` sets `Cache-Control: no-cache` on `/static/*`. Why? `index.html` busts `main.js?v=<asset_version>`, *but* native ES sub-imports (`import ... from "./drawer.js"`) don't carry `?v=`. `no-cache` forces cheap ETag/304 revalidation so browsers never mix old and new ES modules across a deploy.
   - `serve()` passes the `app` object directly to `uvicorn.run(...)` (string imports break PyInstaller) and caps `limit_concurrency=64` in cloud mode to bound RAM/CPU under traffic spikes.

2. **Run-Keyed HTTP & Memory Caching (`src/switch_tracker/web/cache.py`):**
   - `data_version(conn)` executes one $O(1)$ SQL query reading `MAX(run.id)`, latest `run.finished_at`, `MAX(price_point.id)`, `MAX(listing.id)`, enabled store IDs, plus the current UTC hour (because `STALE_AFTER_DAYS` freshness depends on wall-clock time), hashed with 8-byte `blake2b`.
   - `ReadCache` is a thread-safe `OrderedDict` LRU (`max_entries=256`). The instant `data_version()` changes (e.g., a collection finishes), `ReadCache` drops all stale entries automatically—**zero manual cache invalidation bugs**.
   - `cached_json(..., private=...)` canonicalizes query parameters, prefixes private keys with `private:`, sets `Cache-Control: private, no-cache` for admin-only payloads, and returns `304` on RFC 9110 weak ETag match.
   - In `web/routers/data.py`, `/api/health` strips each store's diagnostic `detail` string for public callers and passes `private=admin and settings.is_cloud()` so admin diagnostics can never poison the public cache.

3. **Durable SSE Progress Streaming (`src/switch_tracker/web/routers/events.py`):**
   - `_stream()` tails `run_event` via `EventReader` in `asyncio.to_thread` (guarded by `deps.db_lock`) every `POLL_INTERVAL_S = 0.25s`, capped at `MAX_STREAM_S = 3600s` so abandoned tabs can't leak coroutines forever.
   - Emits `id: {event.seq}\nevent: {event.kind}\ndata: {json}\n\n` with `Cache-Control: no-cache` and `X-Accel-Buffering: no`.

4. **Pydantic Partial-Update Semantics (`src/switch_tracker/web/routers/watch.py`):**
   - `PUT /api/watchlist` uses `item.model_fields_set` to distinguish an **omitted** `target` (`watchlist.KEEP` — e.g., when toggling `Any`/`New only`) from an explicit `target: null` (clear the target price).

### 5.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Server-Sent Events (SSE) backed by `run_event`** | WebSockets or in-memory pub/sub | Progress is strictly server→client. Backing SSE with SQLite `run_event` means refreshing the tab or restarting the server replays the exact run log with zero missed events. |
| **In-process `ReadCache` + `data_version()`** | Redis cache | Data only changes every 6 hours (or on manual run). An $O(1)$ DB version hash + 256-entry LRU eliminates stale-cache bugs and adds 0 external dependencies. |
| **Pure ASGI middleware** | Starlette `BaseHTTPMiddleware` | `BaseHTTPMiddleware` buffers streaming responses and breaks SSE flush latency; pure ASGI is faster and stream-safe. |

### 5.4 Interview Checkpoint

**Q1: Why did you write `SseSafeGZipMiddleware`, `LocalOnly`, and `CloudGuard` as pure ASGI middleware instead of subclassing Starlette's `BaseHTTPMiddleware`?**
> **Model Answer:** Two reasons. First, `BaseHTTPMiddleware` wraps downstream calls in an internal task and buffers response bodies, which breaks real-time Server-Sent Events (`/api/runs/{id}/events`). Second, pure ASGI middleware operates directly on `(scope, receive, send)` before routing or body parsing, with minimal overhead, and lets us place the security guard *outside* `SseSafeGZipMiddleware` so unauthorized requests are rejected with `403`/`404` before any compression or route logic executes.

**Q2: How do you invalidate your in-memory `ReadCache` when a separate worker process finishes writing new prices to SQLite?**
> **Model Answer:** I don't need cross-process cache invalidation messaging at all. Every read calls `data_version(conn)`, a single $O(1)$ SQL query against primary-key `MAX(id)`s, `run.finished_at`, enabled stores, and the current UTC hour, hashed via `blake2b`. `ReadCache` stores `(version, entries)`; the moment a worker inserts a row or finishes a run, `data_version()` returns a new hash, `ReadCache` clears its `OrderedDict` atomically, and all HTTP `ETag`s roll over simultaneously.

**Q3: Why does `RevalidatingStaticFiles` set `Cache-Control: no-cache` on `/static/*` if `index.html` already has `?v={{ asset_version }}`?**
> **Model Answer:** `index.html` appends `?v=` to `app.css` and `main.js`, but `main.js` loads 9 sibling ES modules using relative specifiers (`import ... from "./catalog.js"`) that have no query string. Without `Cache-Control: no-cache`, a browser could execute a freshly fetched `main.js` against a cached, older `catalog.js` after a deploy, causing silent runtime breakage. `no-cache` tells the browser it *may* cache the file, but must revalidate via `ETag` (`304 Not Modified`) before using it.

**Q4: Why does `PUT /api/watchlist` check `"target" in item.model_fields_set`?**
> **Model Answer:** In JSON, omitting `"target"` (when the user only toggles `NEW` vs `ANY`) and sending `"target": null` (when the user explicitly clears their target price) both deserialize to `item.target is None` in Pydantic. Inspecting `item.model_fields_set` cleanly distinguishes "keep existing target" (`watchlist.KEEP`) from "clear target to `None`".

---

## Module 6: Zero-Build Frontend Architecture, Local Watchlist & Accessibility

### 6.1 Conceptual Primer

- **Native ES Modules (`<script type="module">`):** Modern browsers natively support `import`/`export` with strict mode, deferred execution, and lexical module scoping—eliminating the need for Webpack/Vite/Babel for focused applications.
- **Content Security Policy (CSP) & XSS Defense:** Even if an attacker injects HTML, a strict CSP (`default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`) blocks inline `<script>` tags and external script loads. Passing server state via HTML `data-*` attributes instead of inline `<script>window.__DATA__ = ...</script>` keeps CSP strict without needing `'unsafe-inline'` or per-request nonces.
- **Async Race Conditions (Stale Responses):** If a user types `"zelda"` quickly, request #1 (`"ze"`) may return *after* request #2 (`"zelda"`). Without sequence guards, the older response overwrites the newer UI. Incrementing a monotonic counter (`const seq = ++searchSeq;`) and discarding any reply where `seq !== searchSeq` guarantees last-request-wins consistency.
- **WCAG 2.2 AA & Semantic HTML:** Native elements (`<dialog>`, `<button>`, `<details>`, `aria-sort`, `aria-live="polite"`, `prefers-reduced-motion`) provide keyboard navigation, Escape-to-close, focus trapping, and screen-reader announcements out of the box—far more reliably than hand-rolled `<div>` modals.

### 6.2 How Switch Tracker Implements It

1. **Server-Rendered Shell + 10 Native ES Modules (`web/templates/index.html` & `web/static/js/`):**
   - `index.html` renders role-aware markup (hiding admin-only collector/progress/action bars for public users) and passes runtime config cleanly via `<body data-admin='...' data-base="..." data-active-run='...'>`—**zero inline `<script>` tags**, compatible with the strict CSP in `Caddyfile`.
   - JavaScript is cleanly modularized across 10 focused ES modules:
     - `state.js` — Central state (`ADMIN`, `BASE`, `ACTIVE_RUN`, `state`, `shared`), column specs, and `URLSearchParams` serialization (`pageParams()` syncs filters/sort/view to the URL for bookmarking while omitting `offset`).
     - `api.js` — Single `fetch(BASE + path)` wrapper that surfaces HTTP errors explicitly instead of letting `{error}` JSON cause downstream `TypeError`s.
     - `dom.js` — `esc()` HTML escaping, `safeHref()` / `safeImg()` scheme allowlisting, INR formatting, skeleton loaders.
     - `main.js` — Boot orchestrator (`Promise.all([api("/api/summary"), api("/api/health"), api("/api/movers")])`), capture-phase `error` listener for broken box-art fallback (since `<img>` `error` events don't bubble), keyboard shortcuts (`/` focuses search, `Escape` clears/closes), and smooth-scroll quick-jump stat tiles respecting `prefers-reduced-motion`.
     - `catalog.js` — Games & Every-Listing views, faceted filter chips, server-side sort/Load-more with sequence guards.
     - `drawer.js` — Native `<dialog>` detail drawer with a **zero-dependency vanilla SVG multi-store price history chart** (`renderHistoryChart()`), legend layered India-first/cheapest-first, accessible text summary, and focus restoration (`returnFocusEl`).
     - `watchlist.js` — Dual-mode watchlist (see below).
     - `movers.js`, `collector.js`, `actions.js` — Price-drop feed, store fleet health strip, and admin SSE progress consumer.

2. **Dual-Mode Watchlist (`web/static/js/watchlist.js`):**
   - **Admin / Local mode (`ADMIN === true`):** Calls `/api/watchlist` backed by atomic temp-file-and-rename `watchlist.local.json` on disk (with corrupt-file quarantine to `.json.bad-<n>`).
   - **Public Cloud mode (`ADMIN === false`):** Zero user accounts required! Saves watches in `localStorage` under `switch-tracker:watchlist:v1` (capped at `MAX_LOCAL_WATCH = 500`, strictly validated via `normalizeLocalEntry()`). Evaluates live prices against public `/api/games` using a bounded client-side worker pool (`LOCAL_EVAL_CONCURRENCY = 8`) so 100 watched games never flood the server with 100 simultaneous requests. Includes **Export JSON** and **Import JSON** (capped at `MAX_IMPORT_BYTES = 1 MiB`) so users can move watchlists across devices.

### 6.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Vanilla ES modules + Jinja2** | React / Next.js / Vite | Zero `node_modules`, zero bundler config, zero JS supply-chain vulnerabilities, instant reloads, and trivial PyInstaller bundling for a single-page dashboard. |
| **Browser `localStorage` Watchlist (public)** | User accounts, OAuth, sessions, DB tables | Eliminates PII storage, password resets, GDPR/cookie banners, and auth attack surface while giving public visitors instant watchlists with JSON export/import. |
| **Vanilla SVG price chart** | Chart.js / D3 / ECharts | A 100-line pure SVG renderer handles multi-store time-scaled polylines, India-vs-import ordering, and screen-reader summaries with 0 KB of third-party JS. |

### 6.4 Interview Checkpoint

**Q1: Why did you register the broken-image fallback listener with `useCapture = true` in `main.js`?**
> **Model Answer:** In the DOM event model, `error` events on `<img>` elements do **not** bubble up to `document`. Using event delegation on `document` in the **capture phase** (`document.addEventListener("error", handler, true)`) intercepts broken thumbnails for dynamically rendered catalog rows and drawer images without attaching individual `onerror` handlers to hundreds of DOM nodes—and without violating our strict CSP (which forbids inline `onerror="..."` attributes).

**Q2: How does the public Watchlist work without user accounts, and how do you stop a user with 200 watched games from DDoSing your own backend?**
> **Model Answer:** Public watches are stored in `localStorage` (`switch-tracker:watchlist:v1`, capped at 500 entries) and validated by `normalizeLocalEntry()` on read and JSON import (capped at 1 MiB). When evaluating current prices, `evaluateLocalList()` runs a fixed-size async worker pool (`LOCAL_EVAL_CONCURRENCY = 8`) querying `/api/games`—whose responses are cached by `ReadCache` and `ETag`/`Cache-Control`—so a large watchlist never bursts 200 concurrent requests or exhausts Uvicorn's `limit_concurrency=64`.

**Q3: Why pass `admin`, `base`, and `active_run` via `data-*` attributes on `<body>` instead of an inline `<script>` tag?**
> **Model Answer:** Our production `Caddyfile` enforces `Content-Security-Policy: default-src 'self'` with no `'unsafe-inline'`. Any inline `<script>` tag would be blocked by the browser. Reading `document.body.dataset` from an external ES module (`state.js`) keeps the CSP maximally strict and prevents XSS payload execution.

**Q4: How do you prevent stale async responses from corrupting the UI when a user filters or types rapidly?**
> **Model Answer:** Every async loader (`search()`, `loadWatch()`, `openDrawer()`) increments a module-scoped monotonic sequence number (`const seq = ++watchSeq`). When the `await` resolves, if `seq !== watchSeq`, the response is silently discarded before touching the DOM.

---

## Module 7A: Security Boundaries, Cloud Deployment, Backups & CI/CD

### 7A.1 Conceptual Primer

- **Localhost Threats (CSRF & DNS Rebinding):** Binding `127.0.0.1` blocks other machines on the network, *not* malicious websites open in your own browser:
  - **Cross-Site POST (CSRF):** Any webpage can submit a hidden `<form method="POST">` to `http://127.0.0.1:4173/actions/collect` without triggering a CORS preflight.
  - **DNS Rebinding:** An attacker's domain `evil.com` first resolves to their server (serving JS), then flips its DNS record to `127.0.0.1`, making `evil.com` same-origin with your local server.
  - **Defense:** Strictly validate `Host` on *every* request, and require matching `Origin` + `Sec-Fetch-Site: same-origin` on every non-safe method (`POST`/`PUT`/`DELETE`).
- **Reverse Proxy & Trust Boundary (Caddy):** Putting Caddy in front of Uvicorn terminates automatic HTTPS (Let's Encrypt), injects security headers, enforces `basic_auth` on `/admin/*`, and translates external authentication into an internal shared secret header (`X-Tracker-Admin`) while **explicitly stripping** that header on public traffic so clients cannot spoof it.
- **`systemd` Hardening:** Running a service as an unprivileged system user (`tracker`, `/usr/sbin/nologin`) with `ProtectSystem=strict`, `ReadWritePaths=/var/lib/switch-tracker`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, and `RestrictSUIDSGID=yes` confines the process to a single data directory even if compromised.
- **Host-Level Egress Firewall (`iptables` UID-Owner Rules):** Cloud VMs have an unauthenticated Instance Metadata Service (IMDS) at `169.254.169.254`. Blocking outbound traffic from `--uid-owner tracker` to `169.254.0.0/16` and RFC 1918 private subnets (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, plus IPv6 `fc00::/7`, `fe80::/10`) provides kernel-level SSRF defense—protecting even Chromium itself!
- **Encrypted Off-Site Backups with Write-Only PAR:** Encrypting backups locally with `gpg --symmetric --cipher-algo AES256` and uploading via a **write-only** Object Storage Pre-Authenticated Request (PAR) means even a full root compromise of the VM cannot read, list, or delete historical off-site backups.

### 7A.2 How Switch Tracker Implements It

```text
Internet (HTTPS :443)
  │
  ▼ Caddy (deploy/cloud/Caddyfile) — admin API OFF, auto TLS, strict CSP/headers
  ├── GET /robots.txt ──► Disallow: /
  ├── /admin/* ──► bcrypt basic_auth ──► reverse_proxy 127.0.0.1:4173
  │                                       (+ header_up X-Tracker-Admin $TOKEN)
  └── /*       ──► reverse_proxy 127.0.0.1:4173
                    (header_up -X-Tracker-Admin  <-- STRIPPED!)
                         │
                         ▼
                  FastAPI + CloudGuard (127.0.0.1:4173, User=tracker)
                  - Verifies Host == $TRACKER_PUBLIC_HOST
                  - Verifies Origin + Sec-Fetch-Site on mutations
                  - Constant-time hmac.compare_digest(X-Tracker-Admin, token)
                  - Non-admin on non-PUBLIC_GET path ──► 404 (fail-closed)
```

1. **Dual-Mode ASGI Guard (`src/switch_tracker/web/guard.py`):**
   - **`LocalOnly`:** Allows only `127.0.0.1:<port>` and `localhost:<port>`, enforces `Origin` + `Sec-Fetch-Site: same-origin` on mutations, sets `scope["state"]["admin"] = True`.
   - **`CloudGuard`:** Enforces `Host == TRACKER_PUBLIC_HOST` and `https://` `Origin` on mutations. Compares `X-Tracker-Admin` using `hmac.compare_digest()` (preventing timing attacks). Non-admins may **only** access `PUBLIC_GET` (9 read-only endpoints + `/static/*` without `..`); everything else—including `/actions/*`, `/api/watchlist`, `/api/schedule`, `/api/runs/*/events`—returns **404 Not Found** before routing.
   - Notice Caddy **never rewrites `Host` to `127.0.0.1`**: preserving the public `Host` header lets `CloudGuard` verify end-to-end host integrity.

2. **Cloud Operations (`deploy/cloud/`):**
   - **Caddy (`Caddyfile`):** Disables Caddy's unauthenticated `localhost:2019` admin API (`admin off`) so a compromised local process cannot reconfigure Caddy to drop `basic_auth`.
   - **Dashboard & Scheduled Collection (`switch-tracker.service`, `switch-tracker-collect.timer`):** Runs `collect-now` every 6 hours (`OnCalendar=*-*-* 00/6:00:00 Asia/Kolkata`, `Persistent=true`, `RandomizedDelaySec=5min`, `TimeoutStartSec=2h`). `schedule.status()` checks both collection freshness (`overdue` if > 13h) and backup freshness (`backup_overdue` if `offsite-backup.ok` > 36h).
   - **Encrypted Backups (`backup.sh`):** Runs as root to read `/etc/switch-tracker/backup.pass` (`0600`), creates a temp dir (`chmod 711`), drops to `runuser -u tracker` to run `VACUUM INTO` (avoiding root-owned `-wal`/`-shm` files!), verifies `PRAGMA integrity_check == ok`, bundles `*.local.json` + `settings.json`, encrypts with GPG AES-256, uploads via `curl -X PUT` to the write-only OCI PAR URL (passed via stdin `-K -` so the secret URL never appears in `ps` argv!), and touches `offsite-backup.ok`.
   - **Windows Scheduler & Safe Notifications (`schedule.py`):** Registers a Task Scheduler XML with `StartWhenAvailable=true` (catches up missed days) and `LeastPrivilege`. Toast notifications execute a **constant** PowerShell script (`_TOAST_SCRIPT`) reading XML-escaped titles from an environment variable—so a hostile store title can never achieve PowerShell command injection.

3. **Multi-Architecture CI/CD (`.github/workflows/tests.yml`):**
   - Runs on every push/PR to `main` across a **dual-architecture matrix**: `ubuntu-latest` (`x86_64`) and `ubuntu-24.04-arm` (`ARM64`—matching the Oracle Ampere A1 production VM).
   - Gates: `uv sync --all-groups`, Playwright Chromium install, full `pytest` suite (including Playwright browser smoke tests and import-boundary checks), `ruff check .`, `ruff format --check src tests`, and `mypy` strict.

### 7A.3 Why This Design (Tradeoffs & Alternatives Rejected)

| Decision | Alternative Rejected | Why We Chose This |
|---|---|---|
| **Single ARM64 VM + systemd + Caddy + SQLite** | Docker Compose / Kubernetes / Managed RDS | Fits inside Oracle Always Free (2 OCPU / 12 GB RAM, ₹0/month), zero container-networking overhead, native `systemd` sandboxing, and simple `git checkout && uv pip sync --require-hashes` deploys. |
| **Caddy** | Nginx + Certbot | Automatic Let's Encrypt TLS with zero cron jobs, concise 38-line `Caddyfile`, built-in `basic_auth` + header manipulation. |
| **Write-only PAR + GPG AES-256** | AWS/OCI IAM keys on the VM | If the VM is compromised, an attacker with write-only PAR cannot read or wipe previous backups (ransomware-resistant). |

### 7A.4 Interview Checkpoint

**Q1: Why does `Caddyfile` explicitly set `admin off`?**
> **Model Answer:** By default, Caddy exposes an unauthenticated admin REST API on `localhost:2019`. If a compromised Chromium scraper or local process could reach `127.0.0.1:2019`, it could dynamically reload Caddy's config to remove `basic_auth` from `/admin/*` or exfiltrate traffic. Disabling `admin off` removes that entire lateral-movement path.

**Q2: How does `CloudGuard` prevent an attacker from spoofing `X-Tracker-Admin` or guessing the token via timing attacks?**
> **Model Answer:** Two layers: first, Caddy's public `handle` block explicitly strips any client-supplied `X-Tracker-Admin` header (`header_up -X-Tracker-Admin`) before proxying to `127.0.0.1:4173`, and Uvicorn binds only loopback so nobody can bypass Caddy. Second, `CloudGuard` compares the header against the 32+ char token using `hmac.compare_digest()` for constant-time comparison, and returns `404` (rather than `401`/`403`) on non-public paths so admin routes aren't even enumerable.

**Q3: Why does `backup.sh` pass the upload URL to `curl` via `-K - <<< ...` instead of as a command-line argument?**
> **Model Answer:** Command-line arguments are visible to all local users via `ps aux` and `/proc/<pid>/cmdline`. Because the OCI Pre-Authenticated Request URL contains a bearer capability token, passing it through stdin (`-K -`) keeps the secret off the process table.

**Q4: Why does your CI matrix include `ubuntu-24.04-arm` alongside `ubuntu-latest`?**
> **Model Answer:** Production runs on an Oracle Always Free `aarch64` (ARM64) VM. Testing on both `x86_64` and `ARM64` in GitHub Actions catches architecture-specific wheel, SQLite, or Playwright Chromium regressions before they ever reach production.

---

## Module 7B: Real Production Bugs Solved (STAR Interview Stories)

Behavioral and technical interviewers love asking *"Tell me about a tricky production bug you diagnosed and fixed."* Every story below is a **real bug from this repository's git history**—ready to deliver in **STAR** format.

### Story 1: Concurrent FastAPI Threads Racing on Shared `sqlite3.Connection`
- **Situation:** After refactoring the dashboard for public traffic (parallel `Promise.all` boot calls + live SSE tailing), concurrent HTTP requests and `asyncio.to_thread` SSE polls shared a single `sqlite3.Connection` in `web/deps.py`.
- **Task:** Prevent intermittent concurrency crashes under multi-user load without rewriting the entire app to async SQLite or opening a connection per request.
- **Action:** Identified that while `sqlite3.threadsafety == 3` protects individual C calls, it does not serialize interleaved Python cursor lifecycles on one connection. Introduced `deps.db_lock = threading.RLock()`, wrapped all `cached_json` loaders, `data_version()`, SSE `EventReader` calls, `RunLauncher`, and `watch_status()` in `with deps.db_lock:`, and added concurrent multi-threaded stress tests.
- **Result:** Eliminated connection-sharing race conditions completely while keeping p95 read latency under 15 ms (most reads hit `ReadCache` or return `304` without touching SQLite).

### Story 2: `/api/health` Admin `detail` Cache-Poisoning Prevention
- **Situation:** In cloud mode, `/api/health` is both a public endpoint (showing store status) and an admin endpoint (also showing raw error `detail` strings for debugging). Both paths initially shared `ReadCache` and public `Cache-Control` headers.
- **Task:** Ensure internal stack traces and error `detail` strings can never leak to public visitors via the in-memory `ReadCache` or intermediate HTTP proxies.
- **Action:** Added a `private: bool` parameter to `cache.cached_json()`. When `private=True`, it namespaces the cache key (`private:/api/health`), computes a distinct `ETag`, and emits `Cache-Control: private, no-cache`. In `routers/data.py`, `/api/health` strips `detail` when `not is_admin(request)` and passes `private=admin and settings.is_cloud()`.
- **Result:** Zero possibility of admin-to-public cache poisoning, verified by automated tests checking both public and admin responses back-to-back on the same `ReadCache` instance.

### Story 3: `collect.py` `ON CONFLICT` Silently Dropping `image_url` Backfills
- **Situation:** When we added box-art extraction to browser and API adapters, existing listings in `tracker.db` that originally had `image_url = NULL` stayed blank even after fresh collections scraped valid cover URLs.
- **Task:** Backfill missing `image_url` values on re-scrape without letting a transient scrape with a missing image wipe out an already-saved cover.
- **Action:** Inspected `CollectService._persist()` and found the `INSERT ... ON CONFLICT(store_id, sku) DO UPDATE` clause updated `url`, `raw_title`, `platform`, `region`, `condition`, and `last_seen`—but omitted `image_url` entirely. Updated both the `ON CONFLICT` and mutable-SKU `UPDATE` paths to set `image_url = COALESCE(NULLIF(TRIM(excluded.image_url), ''), listing.image_url)`.
- **Result:** Existing listings immediately backfilled covers on the next run while preserving existing covers whenever a subsequent scrape returned `None` or whitespace.

### Story 4: `backup.sh` Root `0700` Temp-Directory Traversal Failure
- **Situation:** In `deploy/cloud/backup.sh`, the script runs as `root` (to read `/etc/switch-tracker/backup.pass`), creates a staging directory with `mktemp -d` (mode `0700`, owned by `root`), creates a `tracker`-owned subdirectory inside it, and runs `runuser -u tracker` to execute `VACUUM INTO "$work/$stamp/tracker.db"`.
- **Task:** Fix the `Permission denied` failure without running SQLite as `root` (which would leave root-owned `-wal`/`-shm` files and break the `tracker` service with `readonly database`).
- **Action:** Diagnosed the POSIX directory-traversal rule: even though `$work/$stamp` was owned by `tracker`, `tracker` lacked execute (`+x`) permission on the parent `$work` (`0700`). Added `chmod 711 "$work"` (traverse-only for non-root, no directory listing) while keeping `$work/$stamp` locked at `install -d -o tracker -g tracker -m 700`.
- **Result:** Clean `VACUUM INTO` execution as `tracker`, intact WAL file ownership, and strict isolation of staging artifacts.

### Story 5: `queries.games()` N+1 Cover Subquery Running Before `LIMIT`
- **Situation:** Adding box-art resolution (`_IMAGE_URL`, which checks `game.cover_url` and falls back to the best in-stock `listing.image_url`) inside the grouped catalog query caused SQLite to evaluate correlated image subqueries for *every* matched game in the database—even during `SELECT COUNT(*)` and for rows discarded by `LIMIT 100`.
- **Task:** Eliminate wasted work so catalog pagination stays fast as the catalog grows.
- **Action:** Refactored `queries.games()` to keep the inner `grouped` CTE minimal (only grouping/ranking columns), paginate first via `ORDER BY ... LIMIT ? OFFSET ?` into an outer `page` subquery, and project `_IMAGE_URL`, `lowest_ever`, `highest_ever`, and `runs_seen` **only on those ≤ 100 rows**.
- **Result:** Cut cover-lookup subqueries per request from $O(\text{all games})$ to $O(\text{page size})$ and kept `COUNT(*)` completely free of cover joins.

### Story 6: `at_lowest` False Positives on Flat-Price Games
- **Situation:** On the public redesign, almost every game in the catalog displayed a green `"lowest ever"` badge—eroding user trust—because any game whose price stayed flat at ₹4,999 across 10 runs satisfied `best_price <= lowest_ever`.
- **Task:** Make `"lowest ever"` mean a genuine historical price drop.
- **Action:** Added `MAX(pp.inr_price) AS highest_ever` to the post-`LIMIT` history projection in `queries.games()` and tightened the predicate to require `runs_seen >= 2`, `best_in_stock`, `best_price <= lowest_ever`, **and** `highest_ever > lowest_ever`.
- **Result:** Eliminated flat-price false positives; `"lowest ever"` now highlights only games that have actually dropped from a higher observed price.

### Story 7: Amazon.in 503 Rush-Hour Interstitial Misclassified as Empty Catalog
- **Situation:** During peak evening traffic, Amazon.in returned an HTTP 503 HTML page saying *"It's rush hour and traffic is piling up on that page."* The browser adapter saw zero product cards, assumed the category had ended, and silently logged a `0`-listing `Ok` run—or kept retrying pages until burning its 25-minute budget.
- **Task:** Detect traffic throttling accurately without false-triggering on legitimate game titles containing words like *"rush hour"* or *"traffic"*.
- **Action:** Built context-gated `detect_amazon_traffic_interstitial()` in `adapters/browser/logic.py`: it returns `None` immediately if `has_results=True`, normalizes curly apostrophes/whitespace, matches 4 specific interstitial patterns, and raises `_StoreBlocked` in `adapter.py` to abort the store cleanly as `Failed` (preserving previous `'ok'` stock data via `_STILL_LISTED`) while redacting sensitive URL params/headers in diagnostics.
- **Result:** Stopped wasted browser budgets and prevented Amazon throttling from falsely delisting hundreds of in-stock games.

### Story 8: Play HQ Infinite Scroll Missing Half the Catalog
- **Situation:** Play HQ's `/brands/nintendo` page initially rendered only a small first batch of product cards, with remaining items lazy-loaded via infinite scroll and an optional `"Load more"` button. The scraper was capturing only the first fold.
- **Task:** Capture the full catalog reliably without writing custom per-store Python code.
- **Action:** Used the declarative `StoreProfile` knobs in `adapters/browser/profiles.py` to configure `scroll_passes=6`, `scroll_settle_ms=800`, and `next_page=("button:has-text('Load more')",)` for `playhq`.
- **Result:** Full ~30-item catalog captured cleanly via data-only profile config—validating the *"per-shop differences are data, not code"* architecture.

---

## Resume Bullets & Quick-Reference Cheat Sheet

### High-Impact Resume Bullets

- **Architected a fault-isolated multi-role price-intelligence platform** (Python 3.12, FastAPI, SQLite WAL, Playwright) tracking physical Nintendo Switch & Switch 2 cartridges across **35 Indian and import retailers**, separating web serving from scraping via isolated worker subprocesses, PID-reuse-safe `run.lock` liveness checks, and a CI-enforced import-boundary test.
- **Cut catalog SQL query latency from 39.6s to ~15ms** (at 3-year simulated history) by replacing full-table `ROW_NUMBER()` window functions with composite-indexed correlated seeks, SQLite single-`MIN()` bare-column aggregation, post-`LIMIT` enrichment, and an $O(1)$ run-versioned `ReadCache` + weak HTTP `ETag`/`304` layer.
- **Engineered a resilient dual-pool async scraper** (`asyncio.Semaphore`: 8 HTTP / 4 Browser) featuring a 4-layer extraction ladder (JSON-LD → hydration state → declarative CSS profiles → regex), DOM-fingerprint click verification, Flipkart self-redirect recovery, context-gated Amazon 503 interstitial detection, and an SSRF-hardened OpenGraph/TitleDB cover enricher.
- **Designed a deterministic cross-store entity matcher** using `NFKD` Unicode folding, data-confirmed publisher prefix stripping, and a `game_redirect` table so matcher improvements retroactively upgrade historical groupings without re-scraping or orphaning watchlists.
- **Deployed a zero-cost, hardened cloud service on ARM64 Linux** using Caddy (`admin off`, strict CSP, `basic_auth`), pure ASGI `CloudGuard` middleware (`hmac.compare_digest`), `systemd` sandboxing, kernel `iptables` UID-owner IMDS/RFC 1918 egress blocks, and AES-256 GPG encrypted `VACUUM INTO` off-site backups; validated across a dual-arch (`x86_64` + `ARM64`) GitHub Actions CI matrix.
- **Built a zero-build, WCAG 2.2 AA vanilla ES-module frontend** (10 native JS modules, native `<dialog>`, vanilla SVG multi-store price-history charts, and a bounded-concurrency `localStorage` public Watchlist with JSON import/export).

### Architecture Invariants Quick Reference

| Invariant | Where Enforced | Why It Matters |
|---|---|---|
| Dashboard never imports Playwright/adapters | `tests/test_import_boundary.py` | Hung Chromium can never take down the web UI |
| At most one unfinished run | `idx_run_active` (`core/db.py`) + `PidLock` (`web/runs.py`) | Prevents overlapping writers and race conditions |
| Dashboard DB access serialized | `deps.db_lock` (`web/deps.py`) | Prevents Python cursor races on shared connection |
| `in_stock` requires latest `'ok'` run + freshness | `_STILL_LISTED` & `_FRESH` (`web/queries.py`) | Delisted/stale items never win "best price" |
| Single `MIN()` in `games()` | `web/queries.py` + `tests/test_queries.py` | Preserves SQLite's bare-column row guarantee |
| `at_lowest` requires `runs_seen >= 2` & price drop | `web/queries.py` | Prevents flat-price false positives |
| Security guard wraps outside GZip | `web/app.py` | Rejects unauthorized traffic before compression |
| Private cache keys separated from public | `web/cache.py` + `web/routers/data.py` | Stops admin `detail` from poisoning public cache |
| No `TRACKER_ADMIN_TOKEN` in workers | `web/runs.py` (`_default_spawn`) | Least privilege if Chromium is compromised |
| `VACUUM INTO` as `tracker` user | `core/db.py`, `deploy/cloud/backup.sh` | Atomic WAL-safe snapshots without root `-wal` lockouts |
