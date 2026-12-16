"""Only the dashboard's own page may talk to the dashboard.

The server binds 127.0.0.1 and has no login, which stops OTHER MACHINES -- not
other WEBSITES. Two attacks get through a loopback bind on their own:

  * Cross-site requests. Any page the user visits can make the browser send a
    form-style POST to http://127.0.0.1:4173/actions/collect (or
    /reset-corrections, or /inspect/...). A "simple" cross-site POST needs no
    CORS preflight, so the request lands and runs even though the attacking
    page can never read the reply.
  * DNS rebinding. A hostile hostname that later resolves to 127.0.0.1 makes
    the attacker's page SAME-ORIGIN with whatever it reaches, so it can read
    every /api/* response and use the watchlist's PUT/DELETE.

Two checks close both, and they are deliberately strict -- every rule here
rejects, none merely warns:

  1. Host, on EVERY method: exactly ``127.0.0.1:<port>`` or ``localhost:<port>``.
     A rebound hostname arrives with the attacker's Host header.
  2. For anything that is not GET/HEAD/OPTIONS: Origin must be
     ``http://<that same Host>``, and Sec-Fetch-Site, when sent, must be
     ``same-origin``. A MISSING Origin is rejected too: every browser sends one
     on a state-changing fetch, and nothing that is not a browser uses this API.

GETs are checked by Host only, because a plain navigation sends no Origin. The
price for that is a rule on the routes, not here: a GET must never change
state. Never add CORS middleware or Access-Control-Allow-Origin to this app.

Pure ASGI rather than a BaseHTTPMiddleware, so it wraps the SSE progress
stream without buffering it, and so ``check`` is a plain function tests can
call with nothing but a dict of headers.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from switch_tracker.web.errors import problem

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_GET = frozenset(
    {
        "/",
        "/rarity",
        "/api/summary",
        "/api/fx",
        "/api/health",
        "/api/movers",
        "/api/facets",
        "/api/games",
        "/api/listings",
        "/api/history",
        "/api/game-history",
        "/api/rarity",
    }
)


def _is_public(method: str, path: str) -> bool:
    if method.upper() not in ("GET", "HEAD"):
        return False
    if path in PUBLIC_GET:
        return True
    return path.startswith("/static/") and ".." not in path


def is_admin(request: Request) -> bool:
    return bool(request.scope.get("state", {}).get("admin", False))


def allowed_hosts(port: int) -> frozenset[str]:
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if port == 80:
        # Browsers omit the scheme's default port from Host and Origin, so on
        # port 80 the page itself sends a bare "127.0.0.1" -- refusing it
        # would lock the dashboard out of its own address.
        hosts |= {"127.0.0.1", "localhost"}
    return frozenset(hosts)


def check(method: str, headers: Mapping[str, str], hosts: frozenset[str], scheme: str = "http") -> str | None:
    """Why this request must be refused, or None if it may proceed.

    ``headers`` keys are lower-case, as ASGI delivers them.
    """
    host = headers.get("host", "").strip().lower()
    if host not in hosts:
        return "This dashboard only answers to its own address."
    if method.upper() in SAFE_METHODS:
        return None
    if headers.get("origin", "").strip().lower() != f"{scheme}://{host}":
        return "Changes can only be made from the dashboard page itself."
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() != "same-origin":
        return "Changes can only be made from the dashboard page itself."
    return None


class LocalOnly:
    """Refuse, with a 403, every request ``check`` rejects -- before routing.

    Before routing on purpose: an unknown path, /static and the SSE stream are
    all covered, and a forged POST to a route that does not exist gets 403, not
    a 404 that would confirm the path is free.
    """

    def __init__(self, app: ASGIApp, port: int) -> None:
        self._app = app
        self._hosts = allowed_hosts(port)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # lifespan (startup/shutdown) carries no request to check.
            await self._app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        reason = check(scope["method"], headers, self._hosts)
        if reason is not None:
            await problem(403, reason)(scope, receive, send)
            return
        scope.setdefault("state", {})["admin"] = True
        await self._app(scope, receive, send)


class CloudGuard:
    """Fail-closed public/admin boundary for cloud deployments."""

    def __init__(self, app: ASGIApp, host: str, token: str) -> None:
        self._app = app
        self._hosts = frozenset({host})
        self._token_bytes = token.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        reason = check(scope["method"], headers, self._hosts, scheme="https")
        if reason is not None:
            await problem(403, reason)(scope, receive, send)
            return
        provided = headers.get("x-tracker-admin", "").encode("latin-1")
        admin = hmac.compare_digest(provided, self._token_bytes)
        if not admin and not _is_public(scope["method"], scope.get("path", "")):
            await problem(404, "Not found")(scope, receive, send)
            return
        scope.setdefault("state", {})["admin"] = admin
        await self._app(scope, receive, send)
