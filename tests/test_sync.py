"""Tests for store-scoped local-to-VM snapshot export and ingestion."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switch_tracker.core import db
from switch_tracker.core.models import (
    AdapterKind,
    Condition,
    Failed,
    Ok,
    Partial,
    Platform,
    RawListing,
    Region,
    StoreConfig,
)
from switch_tracker.services.collect import CollectService
from switch_tracker.services.sync import (
    SCHEMA_VERSION,
    SnapshotError,
    dump_snapshot_bytes,
    export_snapshot,
    ingest_snapshot,
    load_snapshot_bytes,
)
from switch_tracker.web import cache, queries


class _FakeAdapter:
    def __init__(self, kind: AdapterKind, outcomes: dict[str, object]) -> None:
        self.kind = kind
        self._outcomes = outcomes

    async def fetch(self, store: StoreConfig, sink: object) -> object:
        return self._outcomes[store.id]


def _store(store_id: str, kind: AdapterKind = AdapterKind.BROWSER) -> StoreConfig:
    return StoreConfig(
        id=store_id,
        name=store_id.upper(),
        base_url=f"https://{store_id}.example",
        kind=kind,
        currency="INR",
        tier=1,
        enabled=True,
    )


def _listing(store_id: str, sku: str, title: str, price: float, *, url: str | None = None) -> RawListing:
    return RawListing(
        store_id=store_id,
        sku=sku,
        url=url or f"https://{store_id}.example/p/{sku}",
        title=title,
        native_currency="INR",
        native_price=price,
        in_stock=True,
        platform=Platform.SWITCH,
        region=Region.IN,
        condition=Condition.NEW,
    )


@pytest.fixture
def local_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "local.db")
    db.ensure_schema(conn)
    return conn


@pytest.fixture
def vm_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "vm.db")
    db.ensure_schema(conn)
    return conn


class TestSnapshotRoundTrip:
    async def test_export_gzip_and_ingest_preserves_vm_stores_and_busts_cache(
        self, local_conn: sqlite3.Connection, vm_conn: sqlite3.Connection
    ) -> None:
        stores = [
            _store("nistore", AdapterKind.WOOCOMMERCE),
            _store("playasia", AdapterKind.BROWSER),
            _store("amazon_in", AdapterKind.BROWSER),
        ]

        # VM collects nistore while skipping playasia and amazon_in.
        vm_adapters = {
            AdapterKind.WOOCOMMERCE: _FakeAdapter(
                AdapterKind.WOOCOMMERCE,
                {"nistore": Ok((_listing("nistore", "NI-1", "Zelda Breath of the Wild Switch", 3999.0),))},
            )
        }
        await CollectService(vm_conn, adapters=vm_adapters, fx=None).run(
            stores, exclude=("playasia", "amazon_in")
        )
        version_before = cache.data_version(vm_conn)

        # Local Windows PC collects only playasia and amazon_in.
        local_adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {
                    "playasia": Ok(
                        (_listing("playasia", "PA-1", "Zelda Breath of the Wild Switch", 4299.0),)
                    ),
                    "amazon_in": Ok((_listing("amazon_in", "AMZ-1", "Mario Kart 8 Deluxe Switch", 3799.0),)),
                },
            )
        }
        await CollectService(local_conn, adapters=local_adapters, fx=None).run(
            stores, only=("playasia", "amazon_in")
        )

        # Export -> gzip -> decode -> ingest into VM.
        payload = export_snapshot(local_conn, ("playasia", "amazon_in"))
        blob = dump_snapshot_bytes(payload, compress=True)
        decoded = load_snapshot_bytes(blob)

        result = ingest_snapshot(
            vm_conn,
            decoded,
            stores=stores,
            allow_stores=("playasia", "amazon_in"),
        )
        assert result.status == "ok"
        assert result.stores_ingested == 2
        assert result.listings_saved == 2
        assert cache.data_version(vm_conn) != version_before

        # All 3 stores now have live listings on the VM.
        store_ids = {r["store_id"] for r in vm_conn.execute("SELECT store_id FROM listing").fetchall()}
        assert store_ids == {"nistore", "playasia", "amazon_in"}

        # Both Zelda listings matched into the same canonical game on the VM.
        zelda_games = vm_conn.execute(
            "SELECT DISTINCT game_id FROM listing WHERE raw_title LIKE '%Zelda%'"
        ).fetchall()
        assert len(zelda_games) == 1
        assert zelda_games[0]["game_id"] is not None

        # Store health reports all 3 enabled stores as ok.
        health = queries.health(vm_conn)
        by_store = {s["store_id"]: s["status"] for s in health["stores"]}
        assert by_store == {"nistore": "ok", "playasia": "ok", "amazon_in": "ok"}

    async def test_idempotent_reingest_does_not_append_duplicate_price_points(
        self, local_conn: sqlite3.Connection, vm_conn: sqlite3.Connection
    ) -> None:
        stores = [_store("playasia", AdapterKind.BROWSER)]
        local_adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {"playasia": Ok((_listing("playasia", "PA-1", "Metroid Prime Remastered Switch", 3299.0),))},
            )
        }
        await CollectService(local_conn, adapters=local_adapters, fx=None).run(stores, only=("playasia",))
        payload = export_snapshot(local_conn, ("playasia",))

        first = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))
        assert first.status == "ok"
        assert vm_conn.execute("SELECT COUNT(*) c FROM price_point").fetchone()["c"] == 1

        second = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))
        assert second.status == "duplicate"
        assert second.run_id == first.run_id
        assert vm_conn.execute("SELECT COUNT(*) c FROM price_point").fetchone()["c"] == 1


class TestFalloutScenarios:
    async def test_active_vm_run_returns_busy_without_corrupting_db(
        self, local_conn: sqlite3.Connection, vm_conn: sqlite3.Connection
    ) -> None:
        stores = [_store("playasia", AdapterKind.BROWSER)]
        local_adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {"playasia": Ok((_listing("playasia", "PA-1", "Splatoon 3 Switch", 3899.0),))},
            )
        }
        await CollectService(local_conn, adapters=local_adapters, fx=None).run(stores, only=("playasia",))
        payload = export_snapshot(local_conn, ("playasia",))

        # Simulate an active VM collection holding idx_run_active.
        vm_conn.execute("INSERT INTO run (started_at) VALUES (?)", (db.now_iso(),))

        result = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))
        assert result.status == "busy"
        assert result.run_id is None
        assert vm_conn.execute("SELECT COUNT(*) c FROM listing").fetchone()["c"] == 0

    async def test_failed_and_partial_local_runs_preserve_still_listed_invariant(
        self, local_conn: sqlite3.Connection, vm_conn: sqlite3.Connection
    ) -> None:
        stores = [_store("playasia", AdapterKind.BROWSER), _store("amazon_in", AdapterKind.BROWSER)]

        # Run 1: both succeed with 2 listings each.
        run1_adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {
                    "playasia": Ok(
                        (
                            _listing("playasia", "PA-1", "Game One Switch", 3000.0),
                            _listing("playasia", "PA-2", "Game Two Switch", 3100.0),
                        )
                    ),
                    "amazon_in": Ok((_listing("amazon_in", "AMZ-1", "Game Three Switch", 3200.0),)),
                },
            )
        }
        await CollectService(local_conn, adapters=run1_adapters, fx=None).run(
            stores, only=("playasia", "amazon_in")
        )
        r1 = ingest_snapshot(
            vm_conn,
            export_snapshot(local_conn, ("playasia", "amazon_in")),
            stores=stores,
            allow_stores=("playasia", "amazon_in"),
        )
        assert r1.status == "ok"

        # Run 2: playasia is partial (only PA-1), amazon_in fails (503).
        run2_adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {
                    "playasia": Partial(
                        (_listing("playasia", "PA-1", "Game One Switch", 2900.0),),
                        "time budget reached",
                    ),
                    "amazon_in": Failed("rush hour 503"),
                },
            )
        }
        await CollectService(local_conn, adapters=run2_adapters, fx=None).run(
            stores, only=("playasia", "amazon_in")
        )
        r2 = ingest_snapshot(
            vm_conn,
            export_snapshot(local_conn, ("playasia", "amazon_in")),
            stores=stores,
            allow_stores=("playasia", "amazon_in"),
        )
        assert r2.status == "ok"
        assert r2.listings_saved == 1

        # Store health reflects the partial and failed runs transparently.
        health = {s["store_id"]: s for s in queries.health(vm_conn)["stores"]}
        assert health["playasia"]["status"] == "partial"
        assert health["amazon_in"]["status"] == "failed"

        # Neither PA-2 nor AMZ-1 was falsely marked disappeared, because neither
        # store had a newer 'ok' run.
        in_stock_listings = queries.listings(vm_conn, queries.ListingQuery(in_stock_only=True))
        titles = {item["raw_title"] for item in in_stock_listings["rows"]}
        assert titles == {"Game One Switch", "Game Two Switch", "Game Three Switch"}

    def test_rejects_disallowed_store_and_empty_allowlist(self, vm_conn: sqlite3.Connection) -> None:
        stores = [_store("playasia"), _store("nistore", AdapterKind.WOOCOMMERCE)]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "idempotency_key": "k1",
            "exported_at": now,
            "stores": [
                {
                    "store_id": "nistore",
                    "status": "ok",
                    "captured_at": now,
                    "duration_ms": 100,
                    "detail": None,
                    "listings": [],
                }
            ],
        }
        with pytest.raises(SnapshotError, match="allow_stores"):
            ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=())
        with pytest.raises(SnapshotError, match="allowlist"):
            ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))

    def test_rejects_stale_snapshot_unless_forced(self, vm_conn: sqlite3.Connection) -> None:
        stores = [_store("playasia")]
        old = (datetime.now(UTC) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "idempotency_key": "stale-1",
            "exported_at": old,
            "stores": [
                {
                    "store_id": "playasia",
                    "status": "ok",
                    "captured_at": old,
                    "duration_ms": 50,
                    "detail": None,
                    "listings": [],
                }
            ],
        }
        with pytest.raises(SnapshotError, match="older than"):
            ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))

        res = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",), force=True)
        assert res.status == "ok"

    def test_drops_non_http_urls_during_ingest(self, vm_conn: sqlite3.Connection) -> None:
        stores = [_store("playasia")]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "idempotency_key": "xss-1",
            "exported_at": now,
            "stores": [
                {
                    "store_id": "playasia",
                    "status": "ok",
                    "captured_at": now,
                    "duration_ms": 50,
                    "detail": None,
                    "listings": [
                        {
                            "sku": "BAD-1",
                            "url": "javascript:alert(1)",
                            "title": "Bad Link Switch",
                            "platform": "SWITCH",
                            "region": "IN",
                            "condition": "NEW",
                            "image_url": None,
                            "native_currency": "INR",
                            "native_price": 1000.0,
                            "in_stock": True,
                        },
                        {
                            "sku": "PHISH-1",
                            "url": "https://evil.example/p/phish",
                            "title": "Off Domain Link Switch",
                            "platform": "SWITCH",
                            "region": "IN",
                            "condition": "NEW",
                            "image_url": None,
                            "native_currency": "INR",
                            "native_price": 1500.0,
                            "in_stock": True,
                        },
                        {
                            "sku": "GOOD-1",
                            "url": "https://playasia.example/p/good",
                            "title": "Good Link Switch",
                            "platform": "SWITCH",
                            "region": "IN",
                            "condition": "NEW",
                            "image_url": None,
                            "native_currency": "INR",
                            "native_price": 2000.0,
                            "in_stock": True,
                        },
                    ],
                }
            ],
        }
        res = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))
        assert res.status == "ok"
        assert res.listings_saved == 1
        skus = [r["sku"] for r in vm_conn.execute("SELECT sku FROM listing").fetchall()]
        assert skus == ["GOOD-1"]

    def test_rejects_bad_schema_version_and_corrupt_bytes(self, vm_conn: sqlite3.Connection) -> None:
        with pytest.raises(SnapshotError, match="empty"):
            load_snapshot_bytes(b"")
        with pytest.raises(SnapshotError, match="invalid gzip"):
            load_snapshot_bytes(b"\x1f\x8bnot-real-gzip")
        with pytest.raises(SnapshotError, match="schema_version"):
            ingest_snapshot(
                vm_conn,
                {"schema_version": 99},
                stores=[_store("playasia")],
                allow_stores=("playasia",),
            )
        with pytest.raises(SnapshotError, match="schema_version"):
            ingest_snapshot(
                vm_conn,
                {"schema_version": True},
                stores=[_store("playasia")],
                allow_stores=("playasia",),
            )
        with pytest.raises(SnapshotError, match="max_age_hours"):
            ingest_snapshot(
                vm_conn,
                {"schema_version": SCHEMA_VERSION},
                stores=[_store("playasia")],
                allow_stores=("playasia",),
                max_age_hours=-1.0,
            )

    def test_sanitizes_non_http_image_url_and_caps_gzip_bomb(
        self, vm_conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import gzip

        from switch_tracker.services import sync as sync_mod

        stores = [_store("playasia")]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "idempotency_key": "img-1",
            "exported_at": now,
            "stores": [
                {
                    "store_id": "playasia",
                    "status": "ok",
                    "captured_at": now,
                    "duration_ms": 10,
                    "detail": None,
                    "listings": [
                        {
                            "sku": "IMG-1",
                            "url": "https://playasia.example/p/img1",
                            "title": "Cover Test Switch",
                            "platform": "SWITCH",
                            "region": "IN",
                            "condition": "NEW",
                            "image_url": "javascript:alert(1)",
                            "native_currency": "INR",
                            "native_price": 1999.0,
                            "in_stock": True,
                        }
                    ],
                }
            ],
        }
        res = ingest_snapshot(vm_conn, payload, stores=stores, allow_stores=("playasia",))
        assert res.status == "ok"
        assert (
            vm_conn.execute("SELECT image_url FROM listing WHERE sku='IMG-1'").fetchone()["image_url"] is None
        )

        monkeypatch.setattr(sync_mod, "MAX_SNAPSHOT_BYTES", 64)
        bomb = gzip.compress(b'{"a":"' + b"x" * 200 + b'"}')
        with pytest.raises(SnapshotError, match="exceeds"):
            load_snapshot_bytes(bomb)

    def test_converts_non_inr_currency_via_fx_service(self, vm_conn: sqlite3.Connection) -> None:
        from switch_tracker.core.http import PoliteClient
        from switch_tracker.fx.rates import FxService

        vm_conn.execute(
            "INSERT INTO fx_rate (base, quote, rate, rate_date, fetched_at) VALUES (?, ?, ?, ?, ?)",
            ("USD", "INR", 85.0, "2026-12-10", db.now_iso()),
        )
        stores = [_store("playasia")]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "schema_version": SCHEMA_VERSION,
            "idempotency_key": "fx-1",
            "exported_at": now,
            "stores": [
                {
                    "store_id": "playasia",
                    "status": "ok",
                    "captured_at": now,
                    "duration_ms": 10,
                    "detail": None,
                    "listings": [
                        {
                            "sku": "USD-1",
                            "url": "https://playasia.example/p/usd1",
                            "title": "Import Game Switch",
                            "platform": "SWITCH",
                            "region": "JP",
                            "condition": "NEW",
                            "image_url": None,
                            "native_currency": "USD",
                            "native_price": 50.0,
                            "in_stock": True,
                        }
                    ],
                }
            ],
        }
        res = ingest_snapshot(
            vm_conn,
            payload,
            stores=stores,
            allow_stores=("playasia",),
            fx=FxService(vm_conn, PoliteClient()),
        )
        assert res.status == "ok"
        pp = vm_conn.execute("SELECT native_price, inr_price, fx_rate_date FROM price_point").fetchone()
        assert (pp["native_price"], pp["inr_price"], pp["fx_rate_date"]) == (50.0, 4250.0, "2026-12-10")


class TestSyncCliAndSshRetry:
    async def test_cli_export_and_ingest_file_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from switch_tracker import paths
        from switch_tracker.__main__ import main

        local_dir = tmp_path / "local"
        vm_dir = tmp_path / "vm"
        snap_file = tmp_path / "snap.json.gz"

        # Seed local DB with a real store id ("playasia").
        monkeypatch.setenv("TRACKER_DATA_DIR", str(local_dir))
        paths.data_dir.cache_clear()
        local_db = db.connect()
        db.ensure_schema(local_db)
        stores = [_store("playasia", AdapterKind.BROWSER)]
        adapters = {
            AdapterKind.BROWSER: _FakeAdapter(
                AdapterKind.BROWSER,
                {
                    "playasia": Ok(
                        (
                            _listing(
                                "playasia",
                                "PA-9",
                                "Pikmin 4 Switch",
                                4199.0,
                                url="https://www.play-asia.com/pikmin-4/13/70f3",
                            ),
                        )
                    )
                },
            )
        }
        await CollectService(local_db, adapters=adapters, fx=None).run(stores, only=("playasia",))
        local_db.close()

        rc_export = main(["export-snapshot", "--only", "playasia", "--gzip", "--output", str(snap_file)])
        assert rc_export == 0
        assert snap_file.exists()

        # Ingest into fresh VM DB.
        monkeypatch.setenv("TRACKER_DATA_DIR", str(vm_dir))
        paths.data_dir.cache_clear()
        rc_ingest = main(["ingest-snapshot", "--input", str(snap_file), "--allow-stores", "playasia"])
        assert rc_ingest == 0

        # Re-ingesting the same file is an idempotent no-op.
        rc_dup = main(["ingest-snapshot", "--input", str(snap_file), "--allow-stores", "playasia"])
        assert rc_dup == 0

        vm_db = db.connect()
        try:
            assert vm_db.execute("SELECT COUNT(*) c FROM price_point").fetchone()["c"] == 1
        finally:
            vm_db.close()
            paths.data_dir.cache_clear()

    def test_ssh_push_retries_on_exit_busy_and_stops_on_hard_error(self) -> None:
        import subprocess

        from switch_tracker.services.sync import EXIT_BUSY
        from switch_tracker.services.sync_cli import push_bytes_over_ssh

        outcomes = [
            subprocess.CompletedProcess(["ssh"], EXIT_BUSY, b"", b"busy"),
            subprocess.CompletedProcess(["ssh"], EXIT_BUSY, b"", b"busy"),
            subprocess.CompletedProcess(["ssh"], 0, b"ok\n", b""),
        ]
        sleeps: list[float] = []

        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return outcomes.pop(0)

        rc = push_bytes_over_ssh(
            b"payload",
            ssh_target="oracle-vm",
            remote_cmd="ingest",
            retries=3,
            retry_delay_s=15.0,
            runner=fake_run,
            sleeper=sleeps.append,
        )
        assert rc == 0
        assert sleeps == [15.0, 15.0]
        assert seen_cmds[0] == [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "--",
            "oracle-vm",
            "ingest",
        ]

        # Non-busy failure (e.g. exit 2 validation error) does NOT retry.
        hard_sleeps: list[float] = []
        rc_hard = push_bytes_over_ssh(
            b"payload",
            ssh_target="oracle-vm",
            remote_cmd="ingest",
            retries=3,
            retry_delay_s=15.0,
            runner=lambda *a, **kw: subprocess.CompletedProcess(["ssh"], 2, b"", b"bad"),
            sleeper=hard_sleeps.append,
        )
        assert rc_hard == 2
        assert hard_sleeps == []

    def test_run_ingest_returns_busy_when_pid_lock_is_live(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        from switch_tracker import paths
        from switch_tracker.services.sync import EXIT_BUSY
        from switch_tracker.services.sync_cli import run_ingest
        from switch_tracker.web.runs import PidLock

        vm_dir = tmp_path / "vm-busy"
        monkeypatch.setenv("TRACKER_DATA_DIR", str(vm_dir))
        paths.data_dir.cache_clear()
        conn = db.connect()
        db.ensure_schema(conn)
        conn.close()

        # Simulate a live worker holding the PID lock.
        PidLock(paths.lock_path()).write_pid(os.getpid())
        snap_file = tmp_path / "busy.json"
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap_file.write_bytes(
            dump_snapshot_bytes(
                {
                    "schema_version": SCHEMA_VERSION,
                    "idempotency_key": "busy-1",
                    "exported_at": now,
                    "stores": [
                        {
                            "store_id": "playasia",
                            "status": "ok",
                            "captured_at": now,
                            "duration_ms": 10,
                            "detail": None,
                            "listings": [],
                        }
                    ],
                }
            )
        )
        try:
            rc = run_ingest(input_path=str(snap_file), allow_stores_raw="playasia")
            assert rc == EXIT_BUSY
        finally:
            paths.data_dir.cache_clear()
