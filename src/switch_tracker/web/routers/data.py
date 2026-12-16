"""Read-only JSON endpoints."""

from __future__ import annotations

import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from switch_tracker import selection, settings
from switch_tracker.web import cache, queries, rarity
from switch_tracker.web.deps import get_conn
from switch_tracker.web.guard import is_admin

#: FastAPI's Annotated form. The bare Depends()-in-default idiom is a mutable
#: default in every other context, which is why linters flag it.
Conn = Annotated[sqlite3.Connection, Depends(get_conn)]

router = APIRouter(prefix="/api", tags=["data"])


@router.get("/summary")
def summary(request: Request, conn: Conn) -> Response:
    return cache.cached_json(request, conn, "/api/summary", lambda: queries.summary(conn))


@router.get("/fx")
def fx(request: Request, conn: Conn) -> Response:
    """Latest INR exchange rates and customs duty percentage for the import calculator."""
    return cache.cached_json(request, conn, "/api/fx", lambda: queries.fx_rates(conn))


@router.get("/health")
def health(request: Request, conn: Conn) -> Response:
    admin = is_admin(request)

    def _load() -> dict[str, object]:
        payload = queries.health(conn)
        if not admin:
            payload = {
                **payload,
                "stores": [{k: v for k, v in row.items() if k != "detail"} for row in payload["stores"]],
            }
        return payload

    return cache.cached_json(request, conn, "/api/health", _load, private=admin and settings.is_cloud())


@router.get("/movers")
def movers(request: Request, conn: Conn) -> Response:
    return cache.cached_json(request, conn, "/api/movers", lambda: queries.movers(conn))


@router.get("/facets")
def facets(
    request: Request,
    conn: Conn,
    q: str = "",
    platform: str = "",
    region: str = "",
    store: str = "",
    condition: str = "",
    shops: str = "",
    india_only: bool = False,
    in_stock: bool = False,
    game: str = "",
) -> Response:
    """Filter options, counted under the same filters /listings takes."""
    listing_query = _query(
        q, platform, region, store, condition, shops, india_only, in_stock, game, "price", "asc", 100, 0
    )
    return cache.cached_json(request, conn, "/api/facets", lambda: queries.facets(conn, listing_query))


@router.get("/schedule")
def schedule_status() -> dict[str, object]:
    """Whether the daily collection is set up, and when it runs next. READ-ONLY:
    registering a task stays a command-line action, never a web endpoint."""
    from switch_tracker import schedule

    return schedule.status()


@router.get("/history")
def history(id: int, conn: Conn) -> list[dict[str, object]]:
    """A single listing's price series -- the chart under an expanded row."""
    from switch_tracker.web import deps

    with deps.db_lock:
        return queries.history(conn, id)


@router.get("/game-history")
def game_history(request: Request, conn: Conn, game: str = "", platform: str = "") -> Response:
    """Multi-store chronological price series for a matched game."""
    return cache.cached_json(
        request, conn, "/api/game-history", lambda: queries.game_history(conn, game, platform)
    )


def _query(
    q: str,
    platform: str,
    region: str,
    store: str,
    condition: str,
    shops: str,
    india_only: bool,
    in_stock: bool,
    game: str,
    sort: str,
    dir: str,
    limit: int,
    offset: int,
) -> queries.ListingQuery:
    return queries.ListingQuery(
        q=q,
        platform=platform,
        regions=selection.parse_ids(region),
        stores=selection.parse_ids(store),
        condition=condition,
        domestic_only=india_only or shops.strip().upper() == "INDIA",
        in_stock_only=in_stock,
        game=game,
        sort=sort,
        direction=dir,
        limit=limit,
        offset=offset,
    )


@router.get("/games")
def games(
    request: Request,
    conn: Conn,
    q: str = "",
    platform: str = "",
    region: str = "",
    store: str = "",
    condition: str = "",
    shops: str = "",
    india_only: bool = False,
    in_stock: bool = False,
    game: str = "",
    sort: str = "price",
    dir: str = "asc",
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Response:
    """One row per matched game. Takes exactly the filters /listings does."""
    listing_query = _query(
        q, platform, region, store, condition, shops, india_only, in_stock, game, sort, dir, limit, offset
    )
    return cache.cached_json(request, conn, "/api/games", lambda: queries.games(conn, listing_query))


@router.get("/listings")
def listings(
    request: Request,
    conn: Conn,
    q: str = "",
    platform: str = "",
    #: Comma-separated, e.g. ?store=amazon_in,playasia -- the same encoding
    #: /actions/collect?only=a,b uses, so the app has ONE way to spell "a set of
    #: ids". Kept singular in the URL so existing single-value links and
    #: bookmarks (?store=amazon_in) keep working untouched.
    region: str = "",
    store: str = "",
    condition: str = "",
    shops: str = "",
    india_only: bool = False,
    in_stock: bool = False,
    #: A game key from /api/games: just that game's offers.
    game: str = "",
    sort: str = "price",
    dir: str = "asc",
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Response:
    listing_query = _query(
        q, platform, region, store, condition, shops, india_only, in_stock, game, sort, dir, limit, offset
    )
    return cache.cached_json(request, conn, "/api/listings", lambda: queries.listings(conn, listing_query))


@router.get("/rarity")
def rarity_radar(
    request: Request,
    conn: Conn,
    tab: str = "buy_soon",
    q: str = "",
    platform: str = "",
    sort: str = "scarce",
    dir: str = "desc",
    limit: int = Query(default=60, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Response:
    """Rarity Radar: scarce, pre-owned-only, restocked, and sold-out games in India."""
    rarity_query = rarity.RarityQuery(
        tab=tab,
        search=q,
        platform=platform,
        sort=sort,
        direction=dir,
        limit=limit,
        offset=offset,
    )
    return cache.cached_json(request, conn, "/api/rarity", lambda: rarity.rarity(conn, rarity_query))
