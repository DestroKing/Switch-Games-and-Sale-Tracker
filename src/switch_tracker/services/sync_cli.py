"""CLI orchestration for store-scoped snapshot export, ingest, and SSH push."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from switch_tracker import paths, selection, settings
from switch_tracker.config import overrides
from switch_tracker.core import db, matcher
from switch_tracker.core.http import PoliteClient
from switch_tracker.fx.rates import FxService
from switch_tracker.services.sync import (
    DEFAULT_MAX_AGE_HOURS,
    EXIT_BUSY,
    MAX_SNAPSHOT_BYTES,
    SnapshotError,
    dump_snapshot_bytes,
    export_snapshot,
    ingest_snapshot,
    load_snapshot_bytes,
)
from switch_tracker.web.runs import PidLock, RunAlreadyActive, RunLauncher


def run_export(
    *,
    only: str,
    output: str = "-",
    compress: bool = False,
    run_id: int | None = None,
) -> int:
    store_ids = selection.parse_ids(only)
    if not store_ids:
        print("export-snapshot requires --only <store1,store2>", file=sys.stderr)
        return 2

    conn = db.connect()
    db.ensure_schema(conn)
    try:
        payload = export_snapshot(conn, store_ids, run_id=run_id)
    except SnapshotError as exc:
        print(f"export-snapshot failed: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()

    blob = dump_snapshot_bytes(payload, compress=compress)
    if output == "-":
        sys.stdout.buffer.write(blob)
        sys.stdout.buffer.flush()
    else:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    return 0


def _read_bounded_input(input_path: str) -> bytes:
    limit = MAX_SNAPSHOT_BYTES + 1
    if input_path == "-":
        return sys.stdin.buffer.read(limit)
    target = Path(input_path)
    with target.open("rb") as handle:
        return handle.read(limit)


def _snapshot_non_inr_currencies(payload: Mapping[str, Any]) -> list[str]:
    currencies: list[str] = []
    seen: set[str] = set()
    raw_stores = payload.get("stores")
    if not isinstance(raw_stores, list):
        return currencies
    for store_entry in raw_stores:
        if not isinstance(store_entry, Mapping):
            continue
        raw_listings = store_entry.get("listings")
        if not isinstance(raw_listings, list):
            continue
        for item in raw_listings:
            if not isinstance(item, Mapping):
                continue
            cur = item.get("native_currency")
            if isinstance(cur, str):
                code = cur.strip().upper()
                if code and code != "INR" and code not in seen:
                    seen.add(code)
                    currencies.append(code)
    return currencies


def run_ingest(
    *,
    input_path: str = "-",
    allow_stores_raw: str = "",
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    force: bool = False,
) -> int:
    allow_stores = selection.parse_ids(allow_stores_raw) or settings.ingest_allow_stores()
    if not allow_stores:
        print(
            "ingest-snapshot requires --allow-stores <store1,store2> or TRACKER_INGEST_STORES",
            file=sys.stderr,
        )
        return 2

    try:
        raw = _read_bounded_input(input_path)
        payload = load_snapshot_bytes(raw)
    except (OSError, SnapshotError) as exc:
        print(f"ingest-snapshot failed: {exc}", file=sys.stderr)
        return 2

    conn = db.connect()
    db.ensure_schema(conn)
    lock = PidLock(paths.lock_path())
    acquired_lock = False
    try:
        # Coordinate with RunLauncher: reap any crashed worker first, and refuse
        # if a live worker currently holds the lock so reap_stale() cannot kill us.
        RunLauncher(conn, lock).reap_stale()
        if lock.holder_alive():
            print("ingest-snapshot deferred (busy): another worker holds the run lock", file=sys.stderr)
            return EXIT_BUSY
        lock.write_pid(os.getpid())
        acquired_lock = True

        fx = FxService(conn, PoliteClient())
        non_inr = _snapshot_non_inr_currencies(payload)
        if non_inr:
            try:
                asyncio.run(fx.refresh(non_inr))
            except Exception as exc:  # noqa: BLE001 - native prices still persist without live FX
                print(f"ingest-snapshot warning: exchange rates unavailable: {exc}", file=sys.stderr)

        result = ingest_snapshot(
            conn,
            payload,
            stores=overrides.active_stores(),
            allow_stores=allow_stores,
            fx=fx,
            aliases=matcher.load_aliases(),
            backup_dir=paths.backups_dir(),
            max_age_hours=max_age_hours,
            force=force,
        )
    except SnapshotError as exc:
        print(f"ingest-snapshot failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if acquired_lock and lock.read_pid() == os.getpid():
            lock.release()
        conn.close()

    if result.status == "busy":
        print(f"ingest-snapshot deferred (busy): {result.detail}", file=sys.stderr)
        return EXIT_BUSY
    if result.status == "duplicate":
        print(f"ingest-snapshot: duplicate snapshot (already in run {result.run_id}); skipped.")
        return 0

    print(
        f"ingest-snapshot: ingested run {result.run_id} "
        f"({result.stores_ingested} store(s), {result.listings_saved} listing(s))."
    )
    return 0


def _collect_local_stores(store_ids: Sequence[str], *, poll_s: float = 5.0) -> int | None:
    """Run a scoped local collection via RunLauncher and return its run_id, or None on error."""
    conn = db.connect()
    db.ensure_schema(conn)
    launcher = RunLauncher(conn, PidLock(paths.lock_path()))
    try:
        try:
            handle = launcher.start("collect", "--only", selection.format_ids(store_ids))
        except RunAlreadyActive:
            print("A local collection run is already active; aborting sync-push.", file=sys.stderr)
            return None

        print(
            f"Local collection {handle.run_id} started for {', '.join(store_ids)} (worker pid {handle.pid}).",
            file=sys.stderr,
        )
        while launcher.active() == handle.run_id and launcher.worker_alive():
            time.sleep(poll_s)
        launcher.reap_stale()
        print(f"Local collection {handle.run_id} finished.", file=sys.stderr)
        return handle.run_id
    finally:
        conn.close()


def push_bytes_over_ssh(
    blob: bytes,
    *,
    ssh_target: str,
    remote_cmd: str,
    ssh_identity: str | None = None,
    retries: int = 5,
    retry_delay_s: float = 60.0,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Pipe ``blob`` to ``ssh <ssh_target> <remote_cmd>``, retrying on EXIT_BUSY (75)."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    if ssh_identity:
        cmd.extend(["-i", ssh_identity])
    cmd.extend(["--", ssh_target])
    if remote_cmd:
        cmd.append(remote_cmd)

    attempts = max(1, retries + 1)
    for attempt in range(1, attempts + 1):
        proc = runner(cmd, input=blob, capture_output=True, check=False)
        if proc.stdout:
            sys.stdout.buffer.write(proc.stdout)
            sys.stdout.buffer.flush()
        if proc.stderr:
            sys.stderr.buffer.write(proc.stderr)
            sys.stderr.buffer.flush()

        if proc.returncode == 0:
            return 0
        if proc.returncode == EXIT_BUSY and attempt < attempts:
            print(
                f"Remote VM is busy (exit {EXIT_BUSY}); retrying in {retry_delay_s:g}s "
                f"(attempt {attempt}/{attempts - 1})...",
                file=sys.stderr,
            )
            sleeper(retry_delay_s)
            continue
        return proc.returncode
    return EXIT_BUSY


def run_sync_push(
    *,
    only: str,
    ssh_target: str,
    remote_cmd: str = "",
    skip_collect: bool = False,
    retries: int = 5,
    retry_delay_s: float = 60.0,
    ssh_identity: str | None = None,
) -> int:
    store_ids = selection.parse_ids(only)
    if not store_ids:
        print("sync-push requires --only <store1,store2>", file=sys.stderr)
        return 2
    if not ssh_target.strip():
        print("sync-push requires --ssh-target <host>", file=sys.stderr)
        return 2

    run_id: int | None = None
    if not skip_collect:
        run_id = _collect_local_stores(store_ids)
        if run_id is None:
            return EXIT_BUSY

    conn = db.connect()
    db.ensure_schema(conn)
    try:
        payload = export_snapshot(conn, store_ids, run_id=run_id)
    except SnapshotError as exc:
        print(f"sync-push export failed: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()

    blob = dump_snapshot_bytes(payload, compress=True)
    effective_remote_cmd = remote_cmd.strip() or (
        f"switch-tracker ingest-snapshot --input - --allow-stores "
        f"{shlex.quote(selection.format_ids(store_ids))}"
    )
    return push_bytes_over_ssh(
        blob,
        ssh_target=ssh_target.strip(),
        remote_cmd=effective_remote_cmd,
        ssh_identity=ssh_identity,
        retries=retries,
        retry_delay_s=retry_delay_s,
    )
