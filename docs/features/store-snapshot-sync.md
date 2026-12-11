# Feature: Store-Scoped Local-to-VM Snapshot Sync

## Problem

When Switch Tracker runs on a cloud VM (e.g., Oracle Cloud), two browser-based stores (`playasia` and `amazon_in`) are frequently blocked or throttled due to datacenter IP reputation and headless Linux Chromium differences, while they collect reliably on the user's local Windows PC. Copying the raw SQLite database from Windows to the VM would overwrite all other stores, game IDs, run history, and watchlists managed by the VM.

## Target User

Self-hosted single-user operator running Switch Tracker on a cloud VM for the main store fleet and on a local Windows PC for selected stores.

## Non-Goals

- Bypassing Cloudflare, CAPTCHAs, or Amazon bot protection.
- Raw SQLite file replication or bidirectional multi-master database sync.
- Adding a public HTTP write endpoint (the FastAPI server stays read-only; writes stay in worker/CLI processes).
- Changing how `store.enabled` works on the dashboard (`enabled = 1` remains required for listings and store health to appear).

## Requirements & Acceptance Criteria

1. **VM Collection Exclusion (`TRACKER_SKIP_STORES`)**
   - Setting `TRACKER_SKIP_STORES=playasia,amazon_in` causes default/scheduled VM collections (`only` empty) to skip those stores while keeping `store.enabled = 1` in SQLite.
   - Naming a store explicitly via `--only` still overrides the skip list (consistent with how `--only` overrides `enabled`).
   - `needs_browser()` respects the skip list so Chromium is not launched if all enabled browser stores are skipped.
   - Skipped stores are logged as a run warning event so the run log explains why they did not execute.

2. **Snapshot Export (`export-snapshot`)**
   - Exports a versioned JSON envelope (`schema_version: 1`) containing the latest `run_store` outcome (`ok`, `partial`, or `failed`) and corresponding listings for the requested store IDs.
   - Includes a deterministic `idempotency_key` derived from the exported store run(s) so re-exporting the same local run produces the same key.
   - Supports plain JSON and `--gzip` output to stdout (`-`) or a file path.

3. **Snapshot Ingest (`ingest-snapshot`)**
   - Reads plain or gzipped JSON from stdin (`-`) or a file path.
   - Enforces a fail-closed store allowlist (`--allow-stores` or `TRACKER_INGEST_STORES`); rejects unknown or non-allowlisted store IDs.
   - Validates `schema_version`, UTC timestamps, freshness (`--max-age-hours`, default 24h, overridable with `--force`), and listing fields (including `_is_web_url` http/https check).
   - **Idempotency:** Records `idempotency_key` in an additive `ingest_receipt` table. Re-ingesting an already-recorded key exits `0` without appending duplicate `price_point` rows.
   - **Concurrency:** Respects `idx_run_active` (`WHERE finished_at IS NULL`). If a VM run is already active, exits with code `75` (`EX_TEMPFAIL`) without corrupting state.
   - **Data-quality preservation:** Preserves exact `status` (`ok`, `partial`, `failed`) in `run_store`. `failed` stores are recorded as `failed` with `0` listings and do not advance `_STILL_LISTED`. `ok` and `partial` stores reuse the same listing upsert + SKU-rename URL fallback + `price_point` + `FxService` + `matcher.rematch()` pipeline as `CollectService`.
   - **Automatic cache invalidation:** Writing `run`, `price_point`, and `game` rows automatically changes `web.cache.data_version()`.

4. **Automated SSH Push (`sync-push`)**
   - Runs a local store-scoped collection (`--only playasia,amazon_in`, skippable with `--skip-collect`), exports the gzipped snapshot, and pipes it to the VM over `ssh`.
   - Retries automatically with backoff when the VM exits `75` (active run collision).

## Data, Security & Operational Considerations

- **Schema:** Additive `ingest_receipt(idempotency_key TEXT PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES run(id), ingested_at TEXT NOT NULL)` table only; zero changes to the 7 legacy tables.
- **Security:** Uses SSH key authentication (recommended: a dedicated `authorized_keys` entry with `command="... ingest-snapshot --input - --allow-stores playasia,amazon_in",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty`). No new HTTP write surface. All ingested URLs are validated with `_is_web_url()` to prevent `javascript:` XSS.
- **Import boundary:** `serve` continues to never import Playwright or adapters.
- **Recovery:** If a local run fails, `failed` is recorded on the VM for store-health visibility without hiding previously buyable offers until `STALE_AFTER_DAYS` expires. If the PC is offline for days, `STALE_AFTER_DAYS` naturally ages out stale offers.
