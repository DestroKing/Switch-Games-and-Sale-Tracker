"""Argv dispatch -- the exe's five personalities (LLD 3.4).

    serve     the dashboard (default). Launches the others as subprocesses.
    collect   worker: a full collection run
    probe     worker: detect each store's backend, write corrections
    fx        worker: refresh exchange rates
    inspect   worker: the click-to-pick tool, in a VISIBLE window
    spike     the packaging self-check
    match     regroup listings into games (after editing matches.local.json)
    collect-now  start a collection and wait for it -- what a scheduled task runs
    schedule  register/remove the daily scheduled collection (--at HH:MM | --off)

The UI process must never import Playwright or an adapter, so every worker
import lives INSIDE its own branch and never at module level.
tests/test_import_boundary.py asserts this in a subprocess -- it is the test
that keeps a hung Chromium from being able to take the dashboard down.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import multiprocessing
import os
import sys

if sys.stdout is None or sys.stderr is None:
    # A --windowed frozen build has no standard handles at all, so the first
    # print() anywhere would raise. Redirect them at import time, before any
    # other module gets a chance to write.
    #
    # The path comes from paths.data_dir(), NOT a second hand-rolled
    # LOCALAPPDATA join. That duplicate ignored TRACKER_DATA_DIR and was the
    # only place left in the app resolving a writable path outside paths.py --
    # the exact drift that module exists to make unrepresentable. Importing it
    # here is safe: it pulls in os, sys, functools and pathlib and nothing else.
    #
    # The handle is deliberately never closed: it has to outlive this block and
    # stay valid for the whole process, which is exactly what a context manager
    # would prevent -- hence the SIM115 suppression rather than a `with`.
    from switch_tracker import paths

    try:
        _log = open(  # noqa: SIM115 - must stay open for the process lifetime
            paths.data_dir() / "windowed.log", "a", buffering=1, encoding="utf-8"
        )
    except OSError:
        # An unwritable data directory must not stop the app before it can even
        # say so. Discarding output is survivable; failing at import is not, and
        # in a windowed build it would be a process that vanishes silently.
        _log = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - same
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

WORKERS = ("collect", "probe", "fx", "covers", "inspect")


def _owns_its_console() -> bool:
    """True when Windows created this console for us -- i.e. we were double-clicked.

    Such a console is destroyed the instant the process exits, so any output
    flashes past unread. GetConsoleProcessList reports how many processes are
    attached; exactly one means nobody else is here, so we made it.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        buf = (ctypes.c_uint32 * 8)()
        return bool(windll.kernel32.GetConsoleProcessList(buf, 8) == 1)
    except Exception:  # noqa: BLE001 - a console probe must never break startup
        return False


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="switch-tracker", add_help=True)
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=[
            "serve",
            *WORKERS,
            "spike",
            "match",
            "collect-now",
            "schedule",
            "export-snapshot",
            "ingest-snapshot",
            "sync-push",
        ],
    )
    parser.add_argument("--at", default=None, help="for 'schedule': daily time, HH:MM (24h)")
    parser.add_argument("--off", action="store_true", help="for 'schedule': remove the daily collection")
    parser.add_argument(
        "--slot",
        default=None,
        help="for 'collect-now': HH:MM; skip if a successful collection already finished since "
        "the latest such time (the scheduled task passes its own)",
    )
    parser.add_argument("store_id", nargs="?", help="for 'inspect': which store to open")
    parser.add_argument("--run-id", type=int, default=None, help="internal: the run to report into")
    parser.add_argument(
        "--only",
        default="",
        help="for 'collect' / 'export-snapshot' / 'sync-push': comma-separated store ids. "
        "Naming a store overrides its enabled flag and skip list.",
    )
    parser.add_argument("--output", default="-", help="for 'export-snapshot': output file or '-' for stdout")
    parser.add_argument("--gzip", action="store_true", help="for 'export-snapshot': gzip-compress output")
    parser.add_argument("--input", default="-", help="for 'ingest-snapshot': input file or '-' for stdin")
    parser.add_argument(
        "--allow-stores",
        default="",
        help="for 'ingest-snapshot': comma-separated store ids permitted in the snapshot "
        "(falls back to TRACKER_INGEST_STORES)",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=24.0,
        help="for 'ingest-snapshot': reject snapshots older than this many hours (default: 24)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="for 'ingest-snapshot': bypass the --max-age-hours freshness check",
    )
    parser.add_argument(
        "--ssh-target",
        default="",
        help="for 'sync-push': SSH destination (e.g. 'ubuntu@oracle-vm' or an ~/.ssh/config alias)",
    )
    parser.add_argument(
        "--remote-cmd",
        default="",
        help="for 'sync-push': remote command to run over SSH (leave blank when using a forced command "
        "in authorized_keys, or override the remote switch-tracker path)",
    )
    parser.add_argument("--ssh-identity", default=None, help="for 'sync-push': optional SSH private key path")
    parser.add_argument(
        "--skip-collect",
        action="store_true",
        help="for 'sync-push': export and push the latest local run without scraping again",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=5,
        help="for 'sync-push': retry count when the remote VM is busy (exit 75)",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=60.0,
        help="for 'sync-push': seconds to wait between busy retries (default: 60)",
    )
    parser.add_argument("--no-collect", action="store_true", help="serve without collecting first")
    return parser.parse_args(argv)


def _run_worker(command: str, run_id: int, store_id: str | None, only: str = "") -> int:
    if command == "collect":
        from switch_tracker import selection
        from switch_tracker.services import collect_worker

        return asyncio.run(collect_worker.run(run_id, selection.parse_ids(only)))
    if command == "probe":
        from switch_tracker.services import probe_worker

        return asyncio.run(probe_worker.run(run_id))
    if command == "fx":
        from switch_tracker.services import fx_refresh

        return asyncio.run(fx_refresh.run(run_id))
    if command == "covers":
        from switch_tracker.services import cover_fetch

        return asyncio.run(cover_fetch.run(run_id))

    from switch_tracker.services import inspect

    if not store_id:
        print("inspect needs a store id", file=sys.stderr)
        return 2
    return asyncio.run(inspect.run(run_id, store_id))


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "spike":
        from switch_tracker.spike import run

        return run()

    if args.command == "match":
        from switch_tracker.core import db, matcher

        conn = db.connect()
        db.ensure_schema(conn)
        matched = matcher.rematch(conn, matcher.load_aliases())
        games = conn.execute("SELECT COUNT(DISTINCT canonical_title || platform) FROM game").fetchone()[0]
        print(f"Grouped {matched} listings into {games} games.")
        return 0

    if args.command in ("collect-now", "schedule"):
        from switch_tracker import schedule

        if args.command == "collect-now":
            return schedule.collect_now(slot=args.slot)
        return schedule.unregister() if args.off else schedule.register(args.at)

    if args.command in ("export-snapshot", "ingest-snapshot", "sync-push"):
        from switch_tracker.services import sync_cli

        if args.command == "export-snapshot":
            return sync_cli.run_export(
                only=args.only,
                output=args.output,
                compress=args.gzip,
                run_id=args.run_id,
            )
        if args.command == "ingest-snapshot":
            return sync_cli.run_ingest(
                input_path=args.input,
                allow_stores_raw=args.allow_stores,
                max_age_hours=args.max_age_hours,
                force=args.force,
            )
        return sync_cli.run_sync_push(
            only=args.only,
            ssh_target=args.ssh_target,
            remote_cmd=args.remote_cmd,
            skip_collect=args.skip_collect,
            retries=args.retries,
            retry_delay_s=args.retry_delay,
            ssh_identity=args.ssh_identity,
        )

    if args.command == "serve":
        from switch_tracker.web.app import serve

        return serve(collect_on_launch=False if args.no_collect else None)

    if args.run_id is None:
        print(f"'{args.command}' is started by the dashboard, not run directly.", file=sys.stderr)
        return 2
    return _run_worker(args.command, args.run_id, args.store_id, args.only)


def main(argv: list[str] | None = None) -> int:
    # Must precede any import that could spawn, or a frozen build re-executes
    # itself recursively on Windows.
    multiprocessing.freeze_support()

    args = _parse(sys.argv[1:] if argv is None else argv)
    try:
        return _dispatch(args)
    except KeyboardInterrupt:
        return 130
    finally:
        # Without this, double-clicking the exe shows a window that vanishes in
        # under a second and the user has no way to learn why. Only fires when
        # Windows created the console for us.
        if _owns_its_console():
            print("\nPress Enter to close this window...", file=sys.stderr)
            with contextlib.suppress(EOFError, KeyboardInterrupt):
                input()


if __name__ == "__main__":
    raise SystemExit(main())
