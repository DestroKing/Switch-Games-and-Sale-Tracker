"""Every dashboard read, as SQL.

Filtering, sorting and aggregation happen in the database, never in the page.
Shipping 200 rows and sorting them in the browser gives you the cheapest of
those 200 while looking exactly like the cheapest overall -- a wrong answer
wearing a right one's clothes.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from switch_tracker.config.stores import STORES
from switch_tracker.core.matcher import match_key

# Whitelisted, because these land in SQL TEXT rather than as parameters.
SORT_COLUMNS = {
    "price": "latest.inr_price",
    "title": "l.raw_title",
    "store": "s.name",
    "seen": "latest.captured_at",
    "change": "change_pct",
}

#: How many listings must move by the same rounded percentage, in the same
#: currency, before it reads as the currency moving rather than the shops.
FX_CLUSTER_THRESHOLD = 8

#: Show a price movement only when its absolute percentage change exceeds this.
MIN_CHANGE_PCT = 1.0

#: A store whose latest successful ('ok') run is older than this many days is
#: treated as stale: its offers stay visible in history, but are marked
#: in_stock = 0 and cannot win "best price".
STALE_AFTER_DAYS = 3

#: Indian customs duty multiplier applied to abroad store prices (+30.98%).
IMPORT_CUSTOMS_MULTIPLIER = 1.3098


@dataclass(frozen=True, slots=True)
class ListingQuery:
    q: str = ""
    platform: str = ""
    condition: str = ""
    #: Store ids and regions are SETS -- a listing view is far more useful when
    #: you can compare two shops, or Asia against Japan, than when you can look
    #: at exactly one. Empty means "no filter", the same as an empty string does
    #: for the single-valued fields above.
    #:
    #: platform and condition stay single-valued on purpose: their controls are
    #: three-way segmented buttons where the first option already means "all",
    #: so a set would add a state the UI cannot express.
    stores: tuple[str, ...] = ()
    regions: tuple[str, ...] = ()
    in_stock_only: bool = False
    #: A game key (``game.canonical_title``): only that game's listings, across
    #: every region it was matched in. How a Games row expands into its offers.
    game: str = ""
    #: Leave out shops that ship from abroad (StoreConfig.ships_from_abroad):
    #: a watch set to "Indian shops only".
    domestic_only: bool = False
    sort: str = "price"
    direction: str = "asc"
    limit: int = 100
    offset: int = 0

    def sort_column(self) -> str:
        return SORT_COLUMNS.get(self.sort, SORT_COLUMNS["price"])

    def sort_direction(self) -> str:
        return "DESC" if self.direction.lower() == "desc" else "ASC"

    def safe_limit(self) -> int:
        return max(1, min(self.limit, 500))

    def safe_offset(self) -> int:
        return max(0, self.offset)


def _rows(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(row) for row in cursor.fetchall()]


def _escape_like(term: str) -> str:
    """Make a user's search term literal inside a LIKE pattern."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def fx_rates(conn: sqlite3.Connection) -> dict[str, Any]:
    """Latest INR exchange rate per base currency from ``fx_rate``, plus customs duty %."""
    rows = conn.execute(
        """
        SELECT f.base, f.rate, f.rate_date
        FROM fx_rate f
        WHERE f.quote = 'INR'
          AND f.rate_date = (
              SELECT MAX(f2.rate_date) FROM fx_rate f2
              WHERE f2.base = f.base AND f2.quote = 'INR'
          )
        ORDER BY f.base ASC
        """
    ).fetchall()
    rates = {
        str(row["base"]).upper(): {"rate": float(row["rate"]), "date": str(row["rate_date"])}
        for row in rows
        if row["rate"] is not None and float(row["rate"]) > 0
    }
    return {
        "rates": rates,
        "customs_pct": round((IMPORT_CUSTOMS_MULTIPLIER - 1.0) * 100.0, 2),
    }


def summary(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM listing l JOIN store s ON s.id = l.store_id WHERE s.enabled = 1) AS listings, "
        "(SELECT COUNT(DISTINCT l.store_id) FROM listing l JOIN store s ON s.id = l.store_id "
        "WHERE s.enabled = 1) AS stores, "
        "(SELECT COUNT(*) FROM price_point pp JOIN listing l ON l.id = pp.listing_id "
        "JOIN store s ON s.id = l.store_id WHERE s.enabled = 1) AS points, "
        "(SELECT COUNT(*) FROM listing l JOIN store s ON s.id = l.store_id "
        "WHERE s.enabled = 1 AND l.game_id IS NULL) AS unmatched"
    ).fetchone()
    return dict(row)


def has_ever_collected(conn: sqlite3.Connection) -> bool:
    """Has a COLLECTION ever run against this database?

    ``run_store`` is the right table to ask, and ``run`` is not: probe, fx and
    inspect all create a ``run`` row, so a user who has only ever pressed
    "Check stores" would look like they had already collected. Only
    CollectService writes ``run_store``.

    Derived from real state rather than from a "have I done this yet" flag in
    settings, so a deleted or moved database correctly bootstraps itself again
    instead of staying permanently convinced it has already collected.
    """
    return conn.execute("SELECT 1 FROM run_store LIMIT 1").fetchone() is not None


def health(conn: sqlite3.Connection) -> dict[str, Any]:
    """Latest status per enabled store across the fleet, plus last successful run.

    Filtering strictly to the single latest ``run_id`` hid every other store
    after a 2-store specific collection. Selecting the latest ``run_store`` row
    per enabled store preserves fleet visibility, while ``last_ok_at`` tells
    whether a failing store broke today or a month ago.
    """
    run = conn.execute("SELECT id, started_at, finished_at FROM run ORDER BY id DESC LIMIT 1").fetchone()
    if run is None:
        return {"run": None, "stores": []}

    stores = _rows(
        conn.execute(
            """
            SELECT rs.store_id, s.name, s.tier, rs.status, rs.listings_found, rs.duration_ms,
                   rs.detail, rs.run_id,
                   (
                       SELECT COALESCE(r_ok.finished_at, r_ok.started_at)
                       FROM run_store rs_ok
                       JOIN run r_ok ON r_ok.id = rs_ok.run_id
                       WHERE rs_ok.store_id = s.id AND rs_ok.status = 'ok'
                       ORDER BY rs_ok.run_id DESC
                       LIMIT 1
                   ) AS last_ok_at
            FROM store s
            JOIN run_store rs
              ON rs.store_id = s.id
             AND rs.run_id = (
                 SELECT rs2.run_id FROM run_store rs2
                 WHERE rs2.store_id = s.id
                 ORDER BY rs2.run_id DESC
                 LIMIT 1
             )
            WHERE s.enabled = 1
            ORDER BY s.tier, rs.listings_found DESC
            """
        )
    )
    return {"run": dict(run), "stores": stores}


#: The n-th newest price_point ID for one listing, as a scalar subquery.
#:
#: This replaced a window function that ranked EVERY row of price history to
#: find rank 1. That cost is tied to total history, not to the listings on
#: screen, so every collection run made the dashboard slower: measured at 5,000
#: listings per run it went 1.1s at three months, 5.3s at one year, 39.6s at
#: three -- degrading superlinearly once the sort stopped fitting in cache.
#: This form seeks idx_pp_listing_time (listing_id, captured_at DESC) once per
#: listing and stays flat at ~15ms regardless of how much history exists.
#:
#: The ORDER BY carries `id DESC` as a tie-break. Two runs inside the same
#: second give two rows the same captured_at, and "the latest" was previously
#: whichever one the query planner happened to emit first. AUTOINCREMENT makes
#: id monotonic, so this resolves to "later insert wins", deterministically.
#:
#: CONTRACT: embeds `l.id`, so any query using it must alias `listing` as `l`.
#:
#: Formatted at import from a literal, never at call time -- one definition of
#: "newest row for a listing" with no runtime interpolation into SQL.
_NTH_LATEST_ID = """(
    SELECT pp.id FROM price_point pp
    WHERE pp.listing_id = l.id
    ORDER BY pp.captured_at DESC, pp.id DESC
    LIMIT 1 OFFSET {n}
)"""

#: "You can buy it now": the latest price says in stock AND the shop still
#: lists it. A product the shop removed keeps its last price point forever, so
#: without the second half it stayed "in stock" at its old price -- and could
#: win "best price" -- indefinitely. Still listed means: no fully successful run
#: of its store came after its latest price point. Only status 'ok' counts: a
#: partial or failed run can miss a listing that is still for sale.
#:
#: CONTRACT: like _LATEST_ID, expects aliases ``l`` and ``latest``.
_STILL_LISTED = """(latest.run_id >= COALESCE((
    SELECT MAX(rs.run_id) FROM run_store rs WHERE rs.store_id = l.store_id AND rs.status = 'ok'
), 0))"""

#: Freshness check: when a store has at least one 'ok' run, its latest 'ok' run
#: must have finished (or started) within STALE_AFTER_DAYS of now; otherwise
#: fall back to the listing's own latest observation timestamp.
#:
#: CONTRACT: expects aliases ``l`` and ``latest``.
_FRESH = f"""(
    CASE
        WHEN EXISTS (
            SELECT 1 FROM run_store rs WHERE rs.store_id = l.store_id AND rs.status = 'ok'
        ) THEN (
            SELECT COALESCE(r_ok.finished_at, r_ok.started_at)
            FROM run_store rs_ok
            JOIN run r_ok ON r_ok.id = rs_ok.run_id
            WHERE rs_ok.store_id = l.store_id AND rs_ok.status = 'ok'
            ORDER BY rs_ok.run_id DESC
            LIMIT 1
        ) >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{STALE_AFTER_DAYS} days')
        ELSE latest.captured_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{STALE_AFTER_DAYS} days')
    END
)"""

#: CONTRACT: expects aliases ``l``, ``s`` (store), and ``latest``.
_IN_STOCK = f"(latest.in_stock = 1 AND s.enabled = 1 AND {_STILL_LISTED} AND {_FRESH})"

_LATEST_ID = _NTH_LATEST_ID.format(n=0)
_PREVIOUS_ID = _NTH_LATEST_ID.format(n=1)
_CHANGE_PCT = "((latest.inr_price - previous.inr_price) / previous.inr_price) * 100.0"


def _filters(query: ListingQuery) -> tuple[list[str], list[Any]]:
    """WHERE terms shared by listings() and games(), so the two views can never
    disagree about what a filter means. Expects aliases ``l``, ``s`` and ``latest``."""
    where: list[str] = ["s.enabled = 1"]
    params: list[Any] = []

    if query.q:
        # ESCAPE rather than strip. Removing % and _ from the term would turn
        # a search for "%" into an empty term that matches every
        # row -- the filter appears to have broken. Escaping makes a literal
        # "%" search for a literal "%", which correctly finds nothing.
        where.append(r"l.raw_title LIKE ? ESCAPE '\'")
        params.append(f"%{_escape_like(query.q)}%")
    for column, value in (
        ("l.platform", query.platform),
        ("l.condition", query.condition),
    ):
        if value:
            where.append(f"{column} = ?")
            params.append(value)

    for column, values in (
        ("l.store_id", query.stores),
        ("l.region", query.regions),
    ):
        if values:
            # The placeholder COUNT comes from the tuple length; every value is
            # still bound. Nothing the user typed is interpolated into SQL --
            # the same rule the sort whitelist exists to enforce.
            where.append(f"{column} IN ({', '.join('?' * len(values))})")
            params.extend(values)
    if query.in_stock_only:
        where.append(_IN_STOCK)
    if query.game:
        where.append("l.game_id IN (SELECT id FROM game WHERE canonical_title = ?)")
        params.append(query.game)
    if query.domestic_only and (abroad := _abroad()):
        where.append(f"l.store_id NOT IN ({', '.join('?' * len(abroad))})")
        params.extend(abroad)
    return where, params


def _abroad() -> list[str]:
    """Store ids that ship from outside India (see StoreConfig.ships_from_abroad)."""
    return [s.id for s in STORES if s.ships_from_abroad]


def _abroad_set() -> frozenset[str]:
    """Set form of _abroad() for O(1) row annotation."""
    return frozenset(_abroad())


def _landed_expr(store_col: str, price_col: str, abroad: list[str] | None = None) -> tuple[str, list[Any]]:
    """SQL expression for landed INR price: applies IMPORT_CUSTOMS_MULTIPLIER to abroad stores."""
    abroad_list = _abroad() if abroad is None else abroad
    if not abroad_list:
        return price_col, []
    placeholders = ", ".join("?" * len(abroad_list))
    return (
        f"(CASE WHEN {store_col} IN ({placeholders}) "
        f"THEN {price_col} * {IMPORT_CUSTOMS_MULTIPLIER} ELSE {price_col} END)",
        list(abroad_list),
    )


def listings(conn: sqlite3.Connection, query: ListingQuery) -> dict[str, Any]:
    where, params = _filters(query)
    if query.sort == "change":
        # Sorting by movement is most useful as a view of actual movers.
        # Apply this before COUNT and LIMIT so pagination stays consistent,
        # and exclude delisted rows so this view agrees with movers().
        where.append("previous.inr_price IS NOT NULL")
        where.append("previous.inr_price != 0")
        where.append("latest.inr_price != previous.inr_price")
        where.append(_STILL_LISTED)
        where.append(f"ABS({_CHANGE_PCT}) > ?")
        params.append(MIN_CHANGE_PCT)

    clause = f"WHERE {' AND '.join(where)}" if where else ""
    # `latest` is a JOINED ROW, not a projected value. It has to be: in_stock_only
    # filters on it, and sort=price / sort=seen order by it. Selecting the price
    # as a scalar subquery instead would look right and silently break all three.
    # An inner join, so a listing with no price points stays excluded as before.
    from_clause = f"""
        FROM listing l
        JOIN store s ON s.id = l.store_id
        JOIN price_point latest ON latest.id = {_LATEST_ID}
        LEFT JOIN price_point previous ON previous.id = {_PREVIOUS_ID}
        {clause}
    """

    total = conn.execute(f"SELECT COUNT(*) AS n {from_clause}", params).fetchone()["n"]

    sort_column = query.sort_column()
    abroad_list = _abroad()
    order_params: list[Any] = []
    if query.sort == "change":
        # NULL means there is no previous observation yet. Keep those rows at the
        # bottom in both directions rather than letting SQLite put them first
        # when sorting ascending.
        order_by = f"change_pct IS NULL ASC, change_pct {query.sort_direction()}, l.id ASC"
    elif sort_column == SORT_COLUMNS["price"]:
        price_expr, order_params = _landed_expr("l.store_id", "latest.inr_price", abroad_list)
        order_by = f"{price_expr} {query.sort_direction()}, l.id ASC"
    else:
        order_by = f"{sort_column} {query.sort_direction()}, l.id ASC"

    abroad = frozenset(abroad_list)
    rows = _rows(
        conn.execute(
            f"SELECT l.id, l.store_id, l.raw_title, l.url, l.image_url, l.region, l.platform, l.condition, "
            f"s.name AS store, latest.inr_price, latest.native_price, latest.native_currency, "
            f"{_IN_STOCK} AS in_stock, latest.captured_at, "
            f"CASE "
            f"    WHEN previous.inr_price IS NOT NULL "
            f"         AND previous.inr_price != 0 "
            f"         AND latest.inr_price IS NOT NULL "
            f"         AND {_STILL_LISTED} "
            f"         AND ABS({_CHANGE_PCT}) > {MIN_CHANGE_PCT} "
            f"    THEN {_CHANGE_PCT} "
            f"    ELSE NULL "
            f"END AS change_pct "
            f"{from_clause} "
            f"ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, *order_params, query.safe_limit(), query.safe_offset()],
        )
    )
    for row in rows:
        store_id = row.pop("store_id")
        is_abroad = store_id in abroad
        row["ships_from_abroad"] = is_abroad
        price = row.get("inr_price")
        row["landed_price"] = (
            round(price * IMPORT_CUSTOMS_MULTIPLIER)
            if is_abroad and price is not None and price > 0
            else None
        )
    return {"total": total, "rows": rows, "offset": query.safe_offset(), "limit": query.safe_limit()}


#: Whitelisted for the same reason as SORT_COLUMNS: they land in SQL text.
#: "title" sorts the DISPLAYED title, not the match key -- by key, "The Legend
#: of Zelda" filed under L and "Pokémon" under "pokemon", neither where a
#: reader would look. "price" and "deal" are special-cased in games(); see there.
GAME_SORT_COLUMNS = {
    "price": "best_landed_price",
    "title": "title COLLATE NOCASE",
    "offers": "offers",
    "deal": "deal",
}

#: The name a game row shows: the shortest NEW listing title in the group,
#: pre-owned only when nothing new exists. It used to be the CHEAPEST listing's
#: title, so a row read "Super Mario Bros. Wonder - Pre-Owned" -- and a
#: watchlist entry then named itself after a used copy. A scalar subquery, not
#: an aggregate, so the single-MIN() bare-column rule below still holds.
_DISPLAY_TITLE = """(
    SELECT d.raw_title FROM listing d
    JOIN store ds ON ds.id = d.store_id
    JOIN game dg ON dg.id = d.game_id
    WHERE dg.canonical_title = g.canonical_title AND d.platform = l.platform AND ds.enabled = 1
    ORDER BY d.condition = 'PRE_OWNED', length(d.raw_title), d.raw_title
    LIMIT 1
)"""

#: Official/enriched cover URL stored on the game table. Projected only on the
#: outer paginated ``page`` subquery (<= 100 rows) so ``COUNT(*)`` and full-table
#: grouping never pay for cover lookups.
#: CONTRACT: expects outer alias ``page`` with columns ``game`` and ``platform``.
_GAME_COVER_URL = """(
    SELECT TRIM(gc.cover_url)
    FROM game gc
    WHERE gc.canonical_title = page.game
      AND gc.platform = page.platform
      AND gc.cover_url IS NOT NULL
      AND (TRIM(gc.cover_url) LIKE 'https://%' OR TRIM(gc.cover_url) LIKE 'http://%')
    LIMIT 1
)"""

#: Box-art URL from listings: prefer an enabled in-stock NEW listing with a
#: non-empty http(s) image_url. Projected only on the outer paginated ``page``
#: subquery (<= 100 rows).
#: CONTRACT: expects outer alias ``page`` with columns ``game`` and ``platform``.
_LISTING_IMAGE_URL = """(
    SELECT d.image_url
    FROM listing d
    JOIN game dg ON dg.id = d.game_id
    JOIN store ds ON ds.id = d.store_id
    LEFT JOIN price_point dp ON dp.id = (
        SELECT pp.id FROM price_point pp
        WHERE pp.listing_id = d.id
        ORDER BY pp.captured_at DESC, pp.id DESC
        LIMIT 1
    )
    WHERE dg.canonical_title = page.game
      AND d.platform = page.platform
      AND ds.enabled = 1
      AND d.image_url IS NOT NULL
      AND (d.image_url LIKE 'https://%' OR d.image_url LIKE 'http://%')
      AND LOWER(d.image_url) NOT LIKE '%/in_badge.png'
    ORDER BY
      (COALESCE(dp.in_stock, 0) = 1 AND ds.enabled = 1) DESC,
      (d.condition = 'NEW') DESC,
      d.id ASC
    LIMIT 1
)"""

_IMAGE_URL = f"COALESCE({_GAME_COVER_URL}, {_LISTING_IMAGE_URL})"


def games(conn: sqlite3.Connection, query: ListingQuery) -> dict[str, Any]:
    """One row per matched game: its best offer, and how many shops carry it.

    Grouped by title + platform and NOT region, deliberately. The game table
    keys region (Play-Asia's regional SKUs are genuinely different products),
    but "where is this cheapest" is a question ACROSS regions -- an import is
    exactly the alternative being compared. Each row still names its best
    offer's region, so nothing is hidden.

    The best_* columns rely on SQLite's documented bare-column rule: in an
    aggregate query with EXACTLY ONE min() or max(), the other selected columns
    come from the row that produced it. That is what makes "the store and URL
    of the cheapest offer" one pass instead of a second self-join -- and why
    there is no MAX() here: adding one (a price range, say) silently voids the
    rule, and best_store starts naming an arbitrary row. A test pins it.
    """
    where, params = _filters(query)
    abroad_list = _abroad()
    # Rank offers on landed INR cost (+30.98% customs for abroad stores) so an
    # import store only wins "best offer" when genuinely cheaper after duty.
    best_landed_expr, best_landed_params = _landed_expr("l.store_id", "latest.inr_price", abroad_list)
    best_rank_expr = f"(1 - {_IN_STOCK}) * 1e9 + {best_landed_expr}"
    # Offers with NO rupee price (no exchange rate yet) are deliberately NOT
    # filtered out: they still count as offers, so this row's "Offers" agrees
    # with the list its ▸ expands to (listings() keeps them too). MIN() skips
    # their NULL rank, so they can never be chosen as the best offer.
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    grouped = f"""
        SELECT g.canonical_title AS game, l.platform,
               MIN({best_rank_expr}) AS best_rank,
               latest.inr_price AS best_price,
               {best_landed_expr} AS best_landed_price,
               {_IN_STOCK} AS best_in_stock,
               {_DISPLAY_TITLE} AS title,
               l.url AS best_url, l.region AS best_region,
               l.condition AS best_condition, s.name AS best_store,
               l.store_id AS best_store_id,
               COUNT(*) AS offers, COUNT(DISTINCT l.store_id) AS stores
        FROM listing l
        JOIN store s ON s.id = l.store_id
        JOIN game g ON g.id = l.game_id
        JOIN price_point latest ON latest.id = {_LATEST_ID}
        {clause}
        GROUP BY g.canonical_title, l.platform
    """
    grouped_params = [*best_landed_params, *best_landed_params, *params]
    total = conn.execute(f"SELECT COUNT(*) AS n FROM ({grouped})", grouped_params).fetchone()["n"]
    column = GAME_SORT_COLUMNS.get(query.sort, GAME_SORT_COLUMNS["price"])
    # Games you can buy come first in BOTH price directions. Ordering by
    # best_rank alone did that ascending only: descending, its +1e9 offset put
    # every out-of-stock-only game at the very top of "most expensive first".
    # A game with no rupee price at all goes last too: SQLite would otherwise
    # sort its NULL price FIRST ascending, above every real one.
    in_stock_first = "best_price IS NULL, best_in_stock DESC, " if column == "best_landed_price" else ""
    # Lowest/highest price EVER recorded for the game, across every store and
    # every run, in the condition being viewed (so a "New only" watch is
    # compared with new copies' history). Abroad prices use landed cost so a
    # pre-customs import price is never quoted as the game's lowest ever.
    narrow, narrow_params = [], []
    if query.condition:
        narrow.append("AND x.condition = ?")
        narrow_params.append(query.condition)
    if query.domestic_only and abroad_list:
        narrow.append(f"AND x.store_id NOT IN ({', '.join('?' * len(abroad_list))})")
        narrow_params.extend(abroad_list)

    # Cheapest currently buyable offer at any OTHER store (outside the active
    # store filter when one is set, or any store other than the winning store
    # otherwise). Respects condition and domestic_only just like history does.
    # Abroad stores are compared on landed cost (+30.98% customs) so an import
    # only beats an Indian store when it is genuinely cheaper after duty.
    peer_narrow: list[str] = []
    peer_params: list[Any] = []
    if query.stores:
        peer_narrow.append(f"AND l.store_id NOT IN ({', '.join('?' * len(query.stores))})")
        peer_params.extend(query.stores)
    if query.condition:
        peer_narrow.append("AND l.condition = ?")
        peer_params.append(query.condition)
    if query.domestic_only and abroad_list:
        peer_narrow.append(f"AND l.store_id NOT IN ({', '.join('?' * len(abroad_list))})")
        peer_params.extend(abroad_list)

    history_price_expr, history_landed_params = _landed_expr("x.store_id", "pp.inr_price", abroad_list)

    def _history_from(outer: str) -> str:
        return f"""
            FROM price_point pp
            JOIN listing x ON x.id = pp.listing_id
            JOIN store xs ON xs.id = x.store_id
            JOIN game xg ON xg.id = x.game_id
            WHERE xg.canonical_title = {outer}.game
              AND x.platform = {outer}.platform
              AND xs.enabled = 1
              {" ".join(narrow)}
        """

    def _peer_select(outer: str) -> tuple[str, list[Any]]:
        other_store = "" if query.stores else f"AND l.store_id != {outer}.best_store_id"
        peer_price_expr, peer_landed_params = _landed_expr("l.store_id", "latest.inr_price", abroad_list)
        sql = f"""(
            SELECT MIN({peer_price_expr})
            FROM listing l
            JOIN store s ON s.id = l.store_id
            JOIN game g ON g.id = l.game_id
            JOIN price_point latest ON latest.id = {_LATEST_ID}
            WHERE g.canonical_title = {outer}.game
              AND l.platform = {outer}.platform
              AND latest.inr_price IS NOT NULL
              AND latest.inr_price > 0
              AND {_IN_STOCK}
              {other_store}
              {" ".join(peer_narrow)}
        )"""
        return sql, [*peer_landed_params, *peer_params]

    history_params = [
        *history_landed_params,
        *narrow_params,
        *history_landed_params,
        *narrow_params,
        *narrow_params,
    ]

    if column == "deal":
        history = _history_from("sub")
        peer_subquery, full_peer_params = _peer_select("sub")
        direction = query.sort_direction()
        price_tie = "ASC" if direction == "DESC" else "DESC"
        deal_order = (
            f"best_price IS NULL ASC, best_in_stock DESC, "
            f"(peer_savings_pct IS NOT NULL) {direction}, "
            f"COALESCE(peer_savings_pct, 0) {direction}, "
            f"COALESCE(history_drop_pct, 0) {direction}, "
            f"at_lowest_flag {direction}, "
            f"best_landed_price {price_tie}, game ASC, platform ASC"
        )
        rows = _rows(
            conn.execute(
                f"SELECT page.*, {_IMAGE_URL} AS image_url "
                f"FROM ("
                f"    SELECT scored.* FROM ("
                f"        SELECT enriched.*, "
                f"               CASE "
                f"                   WHEN enriched.best_in_stock = 1 "
                f"                        AND enriched.best_landed_price IS NOT NULL "
                f"                        AND enriched.best_landed_price > 0 "
                f"                        AND enriched.peer_price IS NOT NULL "
                f"                        AND enriched.peer_price > enriched.best_landed_price "
                f"                   THEN ((enriched.peer_price - enriched.best_landed_price) "
                f"                         / enriched.peer_price) * 100.0 "
                f"                   ELSE NULL "
                f"               END AS peer_savings_pct, "
                f"               CASE "
                f"                   WHEN enriched.runs_seen >= 2 "
                f"                        AND enriched.best_in_stock = 1 "
                f"                        AND enriched.best_landed_price IS NOT NULL "
                f"                        AND enriched.best_landed_price > 0 "
                f"                        AND enriched.highest_ever IS NOT NULL "
                f"                        AND enriched.highest_ever > enriched.best_landed_price "
                f"                   THEN ((enriched.highest_ever - enriched.best_landed_price) "
                f"                         / enriched.highest_ever) * 100.0 "
                f"                   ELSE NULL "
                f"               END AS history_drop_pct, "
                f"               CASE "
                f"                   WHEN enriched.runs_seen >= 2 "
                f"                        AND enriched.best_in_stock = 1 "
                f"                        AND enriched.best_landed_price IS NOT NULL "
                f"                        AND enriched.lowest_ever IS NOT NULL "
                f"                        AND enriched.highest_ever IS NOT NULL "
                f"                        AND enriched.best_landed_price <= enriched.lowest_ever "
                f"                        AND enriched.highest_ever > enriched.lowest_ever "
                f"                   THEN 1 ELSE 0 "
                f"               END AS at_lowest_flag "
                f"        FROM ("
                f"            SELECT sub.*, "
                f"                   {peer_subquery} AS peer_price, "
                f"                   (SELECT MIN({history_price_expr}) {history}) AS lowest_ever, "
                f"                   (SELECT MAX({history_price_expr}) {history}) AS highest_ever, "
                f"                   (SELECT COUNT(DISTINCT pp.run_id) {history}) AS runs_seen "
                f"            FROM ({grouped}) AS sub"
                f"        ) AS enriched"
                f"    ) AS scored "
                f"    ORDER BY {deal_order} "
                f"    LIMIT ? OFFSET ?"
                f") AS page",
                [
                    *full_peer_params,
                    *history_params,
                    *grouped_params,
                    query.safe_limit(),
                    query.safe_offset(),
                ],
            )
        )
    else:
        history = _history_from("page")
        peer_subquery, full_peer_params = _peer_select("page")
        rows = _rows(
            conn.execute(
                f"SELECT page.*, {_IMAGE_URL} AS image_url, "
                f"{peer_subquery} AS peer_price, "
                f"(SELECT MIN({history_price_expr}) {history}) AS lowest_ever, "
                f"(SELECT MAX({history_price_expr}) {history}) AS highest_ever, "
                f"(SELECT COUNT(DISTINCT pp.run_id) {history}) AS runs_seen "
                f"FROM ("
                f"    SELECT sub.* FROM ({grouped}) AS sub "
                f"    ORDER BY {in_stock_first}{column} {query.sort_direction()}, game ASC, platform ASC "
                f"    LIMIT ? OFFSET ?"
                f") AS page",
                [
                    *full_peer_params,
                    *history_params,
                    *grouped_params,
                    query.safe_limit(),
                    query.safe_offset(),
                ],
            )
        )
    abroad_ids = frozenset(abroad_list)
    for row in rows:
        del row["best_rank"]
        best_store_id = row.pop("best_store_id")
        peer_price = row.pop("peer_price", None)
        best_landed = row.pop("best_landed_price", None)
        row.pop("peer_savings_pct", None)
        row.pop("at_lowest_flag", None)
        is_abroad = best_store_id in abroad_ids
        row["ships_from_abroad"] = is_abroad
        row["best_in_stock"] = bool(row["best_in_stock"])
        best_price = row["best_price"]
        effective_best = (
            best_landed
            if best_landed is not None
            else (
                best_price * IMPORT_CUSTOMS_MULTIPLIER if is_abroad and best_price is not None else best_price
            )
        )
        # "At its lowest" only means something with history and a real drop:
        # on a game seen in one collection, or one whose price never moved,
        # every price is trivially the lowest ever.
        row["at_lowest"] = bool(
            row["runs_seen"] >= 2
            and row["best_in_stock"]
            and effective_best is not None
            and row["lowest_ever"] is not None
            and row["highest_ever"] is not None
            and effective_best <= row["lowest_ever"]
            and row["highest_ever"] > row["lowest_ever"]
        )
        row["landed_price"] = (
            round(best_price * IMPORT_CUSTOMS_MULTIPLIER)
            if is_abroad and best_price is not None and best_price > 0
            else None
        )
        if (
            row["best_in_stock"]
            and effective_best is not None
            and effective_best > 0
            and peer_price is not None
            and peer_price > effective_best
        ):
            row["deal_savings_pct"] = round(((peer_price - effective_best) / peer_price) * 100.0, 1)
            row["deal_peer_price"] = round(peer_price)
        else:
            row["deal_savings_pct"] = None
            row["deal_peer_price"] = None

        highest_ever = row["highest_ever"]
        if (
            row["runs_seen"] >= 2
            and row["best_in_stock"]
            and effective_best is not None
            and effective_best > 0
            and highest_ever is not None
            and highest_ever > effective_best
        ):
            row["history_drop_pct"] = round(((highest_ever - effective_best) / highest_ever) * 100.0, 1)
        else:
            row["history_drop_pct"] = None
    return {"total": total, "rows": rows, "offset": query.safe_offset(), "limit": query.safe_limit()}


def _redirected(conn: sqlite3.Connection, key: str, platform: str) -> str:
    """Follow game_redirect to the key's current spelling; cycles stop where they loop."""
    seen = {key}
    while row := conn.execute(
        "SELECT new_title FROM game_redirect WHERE old_title = ? AND platform = ?", (key, platform)
    ).fetchone():
        if row[0] in seen:
            break
        key = row[0]
        seen.add(key)
    return key


def watch_status(
    conn: sqlite3.Connection, items: list[dict[str, Any]], aliases: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Each watched game with its current best offer, and whether it hit target.

    A hit needs the best offer to be IN STOCK: "₹2,999, sold out" is not a
    price anyone can act on, and alerting on it would train the user to ignore
    the alert.

    ``aliases`` is the matcher's map (match key -> key it groups under). A key
    watched BEFORE an alias was added is resolved through it, or adding the
    alias that fixes a split would silently orphan the watch.
    """
    aliases = aliases or {}
    # ponytail: one games() query per watched item. Watchlists are tens of
    # games, not thousands; batch into one query if that ever stops being true.
    out = []
    for item in items:
        key = aliases.get(item["game"], item["game"])
        # A "New only" watch is the same games() query with the condition
        # filter set, so best price, stock and lowest-ever all agree with it.
        condition = "NEW" if item.get("condition") == "NEW" else ""
        # "Indian shops only": an import's price is before customs and shipping,
        # so it must not be the best offer or set off an alert.
        domestic = item.get("shops") == "INDIA"
        # Watched under an older key: a matcher improvement re-keys the game.
        # Tried in order: the key as stored; the stored key re-run through
        # today's matcher (covers re-keys made before redirects were recorded);
        # then wherever rematch recorded that the key went. The first key that
        # IS a game wins -- even if the condition filter then finds nothing, so
        # a "New only" watch whose game is all pre-owned today reports nothing
        # rather than falling through to some other game's price.
        rekeyed = aliases.get(match_key(item["game"]), match_key(item["game"]))
        platform = item["platform"]
        candidates = [key, rekeyed, _redirected(conn, key, platform), _redirected(conn, rekeyed, platform)]
        resolved = next(
            (
                c
                for c in candidates
                if conn.execute(
                    "SELECT 1 FROM game WHERE canonical_title = ? AND platform = ?", (c, platform)
                ).fetchone()
            ),
            key,
        )
        found = games(
            conn,
            ListingQuery(
                game=resolved, platform=platform, condition=condition, domestic_only=domestic, limit=1
            ),
        )["rows"]
        best = found[0] if found else None
        target = item.get("target")
        effective_price = (
            best["landed_price"]
            if best and best.get("ships_from_abroad") and best.get("landed_price") is not None
            else (best["best_price"] if best else None)
        )
        hit = bool(
            best
            and best["best_in_stock"]
            and effective_price is not None  # no rupee price yet: nothing to compare
            and target is not None
            and effective_price <= target
        )
        out.append({**item, "best": best, "hit": hit})
    # Actionability first: target hits, then lowest-ever, then in-stock,
    # then alphabetical title.
    out.sort(
        key=lambda r: (
            not r["hit"],
            not bool((r["best"] or {}).get("at_lowest")),
            not bool((r["best"] or {}).get("best_in_stock")),
            ((r["best"] or {}).get("title") or r["game"]).lower(),
        )
    )
    return out


def movers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Price changes since each listing's PREVIOUS OBSERVATION.

    ``fx_suspect`` is the synchronised-move check the schema was built to
    support: if many listings in the same currency all moved by the same
    ratio, that is the rupee moving, not the shops. Flagging it keeps a
    currency wobble from reading as a catalogue-wide sale.
    """
    rows = _rows(
        conn.execute(
            # The same seek as listings(), twice: offset 0 is the current
            # observation, offset 1 the one before it. This replaces a second
            # copy of the rank-all-history CTE -- the logic existed in two
            # places, so a fix applied to one left the other slow.
            #
            # A listing with only one price point has no row at offset 1, so the
            # inner join drops it, exactly as `rn = 2` did. A NULL inr_price
            # makes the <> comparison NULL and drops the row, also as before.
            f"""
            SELECT l.id, l.store_id, l.raw_title, l.url, l.region, s.name AS store,
                   latest.native_currency AS currency,
                   latest.inr_price AS now_price, prev.inr_price AS prev_price,
                   latest.in_stock, latest.captured_at,
                   latest.run_id AS cur_run_id,
                   (
                       SELECT MAX(rs.run_id) FROM run_store rs
                       WHERE rs.store_id = l.store_id
                   ) AS last_store_run_id,
                   (
                       SELECT rs.status FROM run_store rs
                       WHERE rs.store_id = l.store_id
                       ORDER BY rs.run_id DESC LIMIT 1
                   ) AS store_status
            FROM listing l
            JOIN store s ON s.id = l.store_id
            JOIN price_point latest ON latest.id = {_LATEST_ID}
            JOIN price_point prev ON prev.id = {_PREVIOUS_ID}
            WHERE s.enabled = 1
            AND latest.inr_price <> prev.inr_price
            AND prev.inr_price > 0
            AND {_STILL_LISTED}
            """
        )
    )

    def pct_of(row: dict[str, Any]) -> float:
        return float(((row["now_price"] - row["prev_price"]) / row["prev_price"]) * 100)

    # Ignore tiny currency and store changes in the movers panel and its counts.
    rows = [row for row in rows if abs(pct_of(row)) > MIN_CHANGE_PCT]

    # Cluster by rounded percentage within a currency.
    clusters = Counter(f"{r['currency']}:{pct_of(r):.1f}" for r in rows)

    abroad = _abroad_set()
    enriched = []
    for row in rows:
        pct = pct_of(row)
        key = f"{row['currency']}:{pct:.1f}"
        store_id = row.pop("store_id")
        cur_run_id = row.pop("cur_run_id")
        last_store_run_id = row.pop("last_store_run_id")
        store_status = row.get("store_status")
        stale = bool(
            last_store_run_id is not None
            and cur_run_id < last_store_run_id
            and store_status in ("failed", "partial")
        )
        enriched.append(
            {
                **row,
                "ships_from_abroad": store_id in abroad,
                "pct": pct,
                "in_stock": bool(row["in_stock"]),
                "stale": stale,
                # A rupee price cannot move because of the rupee.
                "fx_suspect": clusters[key] >= FX_CLUSTER_THRESHOLD and row["currency"] != "INR",
            }
        )

    enriched.sort(key=lambda r: r["pct"])
    return enriched


def _facet_counts(conn: sqlite3.Connection, query: ListingQuery, column: str) -> dict[str, int]:
    """Listings per ``column`` value under ``query``'s filters. LEFT JOIN on the
    latest price, so unpriced listings still count unless in-stock is asked for."""
    where, params = _filters(query)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    sql = (
        f"SELECT {column}, COUNT(*) FROM listing l "
        f"JOIN store s ON s.id = l.store_id "
        f"LEFT JOIN price_point latest ON latest.id = {_LATEST_ID} {clause} GROUP BY {column}"
    )
    return dict(conn.execute(sql, params).fetchall())


def facets(conn: sqlite3.Connection, query: ListingQuery | None = None) -> dict[str, list[dict[str, Any]]]:
    """Filter options built from what is actually in the database.

    Standard faceted counts: each store's count applies every active filter
    EXCEPT the store filter itself (likewise regions), so ticking a store does
    not zero its siblings. Every store/region in the data stays listed, at 0 if
    need be, so a ticked box never vanishes from under the user.
    """
    out = {
        "stores": _rows(
            conn.execute(
                "SELECT s.id, s.name, COUNT(l.id) AS n FROM store s "
                "JOIN listing l ON l.store_id = s.id WHERE s.enabled = 1 GROUP BY s.id ORDER BY s.name"
            )
        ),
        "platforms": _rows(
            conn.execute(
                "SELECT l.platform, COUNT(*) AS n FROM listing l "
                "JOIN store s ON s.id = l.store_id WHERE s.enabled = 1 GROUP BY l.platform ORDER BY n DESC"
            )
        ),
        "regions": _rows(
            conn.execute(
                "SELECT l.region, COUNT(*) AS n FROM listing l "
                "JOIN store s ON s.id = l.store_id WHERE s.enabled = 1 GROUP BY l.region ORDER BY n DESC"
            )
        ),
        "conditions": _rows(
            conn.execute(
                "SELECT l.condition, COUNT(*) AS n FROM listing l "
                "JOIN store s ON s.id = l.store_id WHERE s.enabled = 1 GROUP BY l.condition ORDER BY n DESC"
            )
        ),
    }
    if query is not None:
        stores = _facet_counts(conn, replace(query, stores=()), "l.store_id")
        regions = _facet_counts(conn, replace(query, regions=()), "l.region")
        for s in out["stores"]:
            s["n"] = stores.get(s["id"], 0)
        for r in out["regions"]:
            r["n"] = regions.get(r["region"], 0)
    return out


def history(conn: sqlite3.Connection, listing_id: int) -> list[dict[str, Any]]:
    """One listing's price series, oldest first."""
    return _rows(
        conn.execute(
            "SELECT captured_at, inr_price, native_price, native_currency, in_stock, fx_rate_date "
            "FROM price_point WHERE listing_id = ? ORDER BY captured_at ASC",
            (listing_id,),
        )
    )


def game_history(conn: sqlite3.Connection, game: str, platform: str = "") -> list[dict[str, Any]]:
    """Chronological price points across all listings of a matched game."""
    if not game:
        return []
    where = ["g.canonical_title = ?", "s.enabled = 1"]
    params: list[Any] = [game]
    if platform:
        where.append("l.platform = ?")
        params.append(platform)
    clause = " AND ".join(where)
    rows = _rows(
        conn.execute(
            f"""
            SELECT l.id AS listing_id, l.store_id, s.name AS store,
                   l.condition, l.region, pp.captured_at, pp.inr_price, pp.in_stock
            FROM price_point pp
            JOIN listing l ON l.id = pp.listing_id
            JOIN game g ON g.id = l.game_id
            JOIN store s ON s.id = l.store_id
            WHERE {clause}
            ORDER BY pp.captured_at ASC, pp.id ASC
            """,
            params,
        )
    )
    abroad = _abroad_set()
    for row in rows:
        row["ships_from_abroad"] = row["store_id"] in abroad
        row["in_stock"] = bool(row["in_stock"])
    return rows
