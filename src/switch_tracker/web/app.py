"""The dashboard process.

This module and everything it imports must NEVER pull in Playwright or an
adapter.  tests/test_import_boundary.py asserts that in a subprocess, and it
is the test that keeps the whole design honest: the moment the UI can scrape,
a hung Chromium takes the dashboard down with it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from switch_tracker import resources, settings
from switch_tracker.config import overrides
from switch_tracker.core import db
from switch_tracker.web import deps, queries
from switch_tracker.web.cache import ReadCache
from switch_tracker.web.errors import json_error_handler
from switch_tracker.web.guard import CloudGuard, LocalOnly
from switch_tracker.web.routers import actions, data, events, pages, watch


class RevalidatingStaticFiles(StaticFiles):
    """Serve static assets with ``Cache-Control: no-cache``.

    ``index.html`` versions ``main.js?v=...``, but static ES sub-module imports
    (``./api.js``, ``./drawer.js``, etc.) are requested without a query token.
    ``no-cache`` forces ETag/304 revalidation so upgrades never mix old and new
    sub-modules.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class SseSafeGZipMiddleware:
    """Compress responses >= ``minimum_size`` while never buffering SSE streams."""

    def __init__(self, app: ASGIApp, minimum_size: int = 500) -> None:
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            accept = Headers(scope=scope).get("accept", "")
            if path.endswith("/events") or "text/event-stream" in accept.lower():
                await self.app(scope, receive, send)
                return
        await self._gzip(scope, receive, send)


@dataclass(frozen=True, slots=True)
class LaunchDecision:
    collect: bool
    message: str | None = None


def launch_collect_decision(
    *, configured: bool, override: bool | None, probed: bool, already_collected: bool
) -> LaunchDecision:
    """Should opening the dashboard start a collection?

    Only to BOOTSTRAP an empty database -- never on every launch.

    Automatically scraping fourteen shops each time the app opens is a cost the
    user did not ask for, and it is the behaviour least likely to match what
    they wanted: they may be opening the dashboard to read yesterday's prices,
    not to spend several minutes gathering today's. Once history exists,
    collecting is an explicit act -- the "Collect prices" button.

    Pure on purpose. The interesting part of ``serve`` is this decision, and a
    function taking four booleans can be tested exhaustively without binding a
    port or launching a worker.
    """
    if not (configured if override is None else override):
        return LaunchDecision(False)

    # Never before the stores have been checked once. Collecting against
    # unverified store kinds produces a screen of failures that look like
    # broken code and are really an uncorrected store list.
    if not probed:
        return LaunchDecision(False, "First run: press 'Check stores' before collecting.")

    if already_collected:
        return LaunchDecision(
            False,
            "Price history already exists, so nothing is being collected automatically. "
            "Press 'Collect prices' when you want a fresh run.",
        )

    return LaunchDecision(True)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    # A worker killed mid-run, or a machine that slept, would otherwise leave
    # the app permanently convinced a collection is in progress.
    deps.get_launcher().reap_stale()
    yield


def create_app(port: int) -> FastAPI:
    """``port`` has no default on purpose: the guard's allowed Host and Origin
    are built from it, and a default that differed from the bound port would
    lock the real page out while looking configured."""
    # Fail loudly at startup rather than racing quietly under load.
    db.assert_threadsafe()

    app = FastAPI(title="switch-tracker", docs_url=None, redoc_url=None, lifespan=_lifespan)
    app.state.read_cache = ReadCache()
    # Guard middleware is added AFTER SseSafeGZipMiddleware so it wraps the
    # outside and rejects forbidden hosts/origins/paths before compression runs.
    app.add_middleware(SseSafeGZipMiddleware, minimum_size=500)
    if settings.is_cloud():
        host, token = settings.cloud_config()
        app.add_middleware(CloudGuard, host=host, token=token)
    else:
        app.add_middleware(LocalOnly, port=port)

    app.mount("/static", RevalidatingStaticFiles(directory=str(resources.static_dir())), name="static")
    app.include_router(pages.router)
    app.include_router(data.router)
    app.include_router(watch.router)
    app.include_router(actions.router)
    app.include_router(events.router)
    app.add_exception_handler(Exception, json_error_handler)
    return app


def serve(collect_on_launch: bool | None = None) -> int:
    """Run the dashboard. Blocks until stopped."""
    import uvicorn

    config = settings.load()
    app = create_app(config.port)

    # A database collected before matching existed has listings and no games.
    # Group it once here, so the Games view works now rather than after the
    # next 20-minute collection. After that, every collection regroups itself.
    conn = deps.get_conn()
    if conn.execute("SELECT 1 FROM game LIMIT 1").fetchone() is None and (
        conn.execute("SELECT 1 FROM listing LIMIT 1").fetchone() is not None
    ):
        from switch_tracker.core import matcher

        try:
            print(f"  Grouped {matcher.rematch(conn, matcher.load_aliases())} listings into games.")
        except sqlite3.Error as exc:
            # Typically "database is locked": a (scheduled) collection is mid-write.
            # That collection regroups everything when it finishes, so a
            # dashboard that refused to start here would be all cost, no gain.
            print(f"  (games not grouped yet -- {exc}; the running collection will do it)")

    decision = launch_collect_decision(
        configured=config.collect_on_launch,
        override=collect_on_launch,
        probed=overrides.has_been_probed(),
        already_collected=queries.has_ever_collected(deps.get_conn()),
    )
    if decision.message:
        print(f"  {decision.message}")

    if decision.collect:
        # Bootstrapping an empty database, once. Failure here is non-fatal:
        # an empty screen with a readable reason beats no screen at all.
        try:
            deps.get_launcher().start("collect")
        except Exception as exc:  # noqa: BLE001
            print(f"  (could not start the launch collection: {exc})")

    print(f"\n  Dashboard: http://127.0.0.1:{config.port}")
    print("  Close this window to stop it.\n")

    # The app OBJECT, never the "module:app" string form -- string import does
    # not survive freezing.
    if settings.is_cloud():
        uvicorn.run(app, host="127.0.0.1", port=config.port, log_level="warning", limit_concurrency=64)
    else:
        uvicorn.run(app, host="127.0.0.1", port=config.port, log_level="warning")
    return 0
