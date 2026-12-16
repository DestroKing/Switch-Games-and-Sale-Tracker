"""Rarity Radar query and classification logic.

Computes per-game Indian retail scarcity, pre-owned-only status, historical
depletion, restock signals, and landed import comparisons (+30.98% customs duty)
in a single SQLite CTE pass, without opaque black-box scores.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from switch_tracker.web import queries

#: Indian customs duty multiplier applied to abroad store prices (+30.98%).
IMPORT_CUSTOMS_MULTIPLIER = queries.IMPORT_CUSTOMS_MULTIPLIER

VALID_TABS = ("buy_soon", "pre_owned", "oop", "restocked", "gone", "low_supply", "niche")
VALID_PLATFORMS = ("", "SWITCH", "SWITCH2")
VALID_SORTS = ("scarce", "price", "age", "title")

#: Major physical Switch publishers used as a demand corroborator alongside
#: release age (>= 3 years) so eShop shovelware does not false-positive.
_KNOWN_PHYSICAL_PUBLISHERS = (
    "nintendo",
    "capcom",
    "square enix",
    "bandai namco",
    "sega",
    "atlus",
    "konami",
    "ubisoft",
    "electronic arts",
    "warner bros",
    "2k",
    "take-two",
    "bethesda",
    "activision",
    "blizzard",
    "rockstar",
    "koei tecmo",
    "nis america",
    "xseed",
    "marvelous",
    "spike chunsoft",
    "aksys",
    "idea factory",
    "limited run",
    "fangamer",
    "iam8bit",
    "devolver",
    "team17",
    "focus",
    "thq nordic",
    "deep silver",
    "plaion",
    "level-5",
    "microsoft",
    "mojang",
    "disney",
    "pokemon",
    "pokémon",
    "snk",
    "arc system works",
    "falcom",
    "pqube",
    "microids",
    "merge games",
    "super rare",
    "strictly limited",
    "red art",
    "505 games",
    "annapurna",
    "astragon",
    "cd projekt",
    "ea sports",
    "gearbox",
    "humble games",
    "inticreates",
    "inti creates",
    "kalypso",
    "klei",
    "maximum games",
    "modus games",
    "nacon",
    "numskull",
    "outright games",
    "paradox",
    "private division",
    "raw fury",
    "skybound",
    "sony",
    "tinybuild",
    "wayforward",
)

_TITLE_WORDS_SQL = (
    "' ' || LOWER(REPLACE(REPLACE(REPLACE(REPLACE("
    "l.raw_title, '(', ' '), ')', ' '), '-', ' '), '#', ' ')) || ' '"
)

#: SQL expression matching boutique limited-print release markers on l.raw_title.
_LIMITED_PRINT_SQL = f"""(
    LOWER(l.raw_title) LIKE '%limited run%'
    OR LOWER(l.raw_title) LIKE '%red art%'
    OR LOWER(l.raw_title) LIKE '%strictly limited%'
    OR LOWER(l.raw_title) LIKE '%super rare%'
    OR ({_TITLE_WORDS_SQL}) LIKE '% lrg %'
    OR ({_TITLE_WORDS_SQL}) LIKE '% slg %'
)"""

#: SQL expression for an active, still-listed, fresh out-of-stock listing.
_OOS_LISTED = f"(latest.in_stock = 0 AND s.enabled = 1 AND {queries._STILL_LISTED} AND {queries._FRESH})"


@dataclass(frozen=True, slots=True)
class RarityQuery:
    tab: str = "buy_soon"
    search: str = ""
    platform: str = ""
    sort: str = "scarce"
    direction: str = "desc"
    limit: int = 60
    offset: int = 0

    def normalized_tab(self) -> str:
        val = self.tab.strip().lower()
        return val if val in VALID_TABS else "buy_soon"

    def normalized_platform(self) -> str:
        val = self.platform.strip().upper()
        return val if val in ("SWITCH", "SWITCH2") else ""

    def normalized_sort(self) -> str:
        val = self.sort.strip().lower()
        return val if val in VALID_SORTS else "scarce"

    def normalized_direction(self) -> str:
        return "asc" if self.direction.strip().lower() == "asc" else "desc"

    def safe_limit(self) -> int:
        return max(1, min(self.limit, 500))

    def safe_offset(self) -> int:
        return max(0, self.offset)


#: Packaging / collector's-box markers that are inherently limited-run SKUs
#: rather than the base game disappearing from the Indian market.
_COLLECTOR_SKU_RE = re.compile(
    r"\b(collectors?|steelbook|special|day\s+one|launch|chosen|dual\s+pack|double\s+pack|bundle)\b",
    re.IGNORECASE,
)
#: Edition words that may be either a special SKU (when a base game exists) or
#: the ONLY Switch release (e.g. "Disgaea 5 Complete", "Pikmin 3 Deluxe").
_OPTIONAL_EDITION_WORDS = frozenset({"deluxe", "ultimate", "complete", "gold", "definitive", "goty"})


def _base_title_without_edition(canonical_title: str) -> str | None:
    words = canonical_title.split()
    stripped = [w for w in words if w not in _OPTIONAL_EDITION_WORDS]
    if len(stripped) == len(words) or not stripped:
        return None
    return " ".join(stripped)


def _has_india_sibling(
    canonical_title: str,
    platform: str,
    tokens_by_platform: dict[str, list[frozenset[str]]],
) -> bool:
    """True if a plausible-price India game on the same platform shares all core tokens.

    Prevents a Pre-Owned or Sold-Out listing from false-positiving when in-stock
    copies exist under a slightly different edition/publisher name (e.g. 'FIFA 20'
    vs 'FIFA 20 Legacy', 'Anonymous;Code' vs '... Steelbook Launch').
    Never suppresses across sequel numbers (any extra digit token).
    """
    kt = frozenset(canonical_title.split())
    if len(kt) < 2:
        return False
    for nt in tokens_by_platform.get(platform, ()):
        if nt == kt:
            continue
        if kt < nt:
            extra = nt - kt
            if not any(any(ch.isdigit() for ch in w) for w in extra):
                return True
        elif nt < kt and len(nt) >= 2 and len(kt - nt) == 1:
            extra = kt - nt
            if not any(any(ch.isdigit() for ch in w) for w in extra) and "vs" not in extra:
                return True
    return False


def _has_wide_india_sibling(
    canonical_title: str,
    platform: str,
    wide_tokens_by_platform: dict[str, list[frozenset[str]]],
    *,
    single_store_only: bool = False,
) -> bool:
    """True if a widely available (>= 4 buyable India stores) sibling exists on the same platform.

    Catches 1-store SEO-tail/promo/code-in-box/typo variants (e.g. 'legend zelda tears kingdom
    open world adventure' when 'legend zelda tears kingdom' is in 19 stores, or 'pokemon z a'
    when 'pokemon legends z a' is in 15 stores). Never matches numeric-only titles ('1 2') or
    sequel digit differences.
    """
    kt = frozenset(canonical_title.split())
    if len(kt) < 2 or all(w.isdigit() for w in kt):
        return False
    for wt in wide_tokens_by_platform.get(platform, ()):
        if wt == kt or len(wt) < 2 or all(w.isdigit() for w in wt):
            continue
        # Longer SEO/promo/variant duplicate of a widely available base game (wt < kt).
        if wt < kt:
            extra = kt - wt
            if not any(any(ch.isdigit() for ch in w) for w in extra) and "vs" not in extra:
                return True
        # Shorter 1-store title missing subtitle/edition word of a widely available game (kt < wt).
        elif single_store_only and kt < wt:
            extra = wt - kt
            if not any(any(ch.isdigit() for ch in w) for w in extra) and "vs" not in extra:
                return True
    return False


def _is_known_publisher(publisher: str | None) -> bool:
    if not publisher:
        return False
    low = publisher.lower()
    return any(p in low for p in _KNOWN_PHYSICAL_PUBLISHERS)


def _parse_release_age(release_date: str | None, today: date) -> tuple[int | None, float | None]:
    if not release_date:
        return None, None
    try:
        parsed = date.fromisoformat(release_date.strip()[:10])
    except ValueError:
        return None, None
    age_years = round((today - parsed).days / 365.25, 1)
    return parsed.year, max(0.0, age_years)


def _game_has_metadata_columns(conn: sqlite3.Connection) -> tuple[bool, bool]:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(game)").fetchall()}
    return ("release_date" in cols, "publisher" in cols)


def _history_days(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT CAST(ROUND(
            julianday(COALESCE(MAX(finished_at), MAX(started_at))) - julianday(MIN(started_at))
        ) AS INTEGER) AS days
        FROM run
        """
    ).fetchone()
    if row is None or row["days"] is None:
        return 0
    return max(0, int(row["days"]))


def _fetch_images(conn: sqlite3.Connection, keys: list[tuple[str, str]]) -> dict[tuple[str, str], str | None]:
    """Resolve cover/listing image URLs only for the paginated slice."""
    if not keys:
        return {}
    images: dict[tuple[str, str], str | None] = {}
    for canonical_title, platform in keys:
        row = conn.execute(
            f"SELECT {queries._IMAGE_URL} AS image_url FROM (SELECT ? AS game, ? AS platform) AS page",
            (canonical_title, platform),
        ).fetchone()
        images[(canonical_title, platform)] = row["image_url"] if row is not None else None
    return images


def _format_inr(amount: float | int) -> str:
    return f"₹{round(amount):,}"


def _build_reasons(
    *,
    tab: str,
    tier: str | None,
    platform: str,
    india_new_buyable: int,
    india_buyable_stores: int,
    india_oos_stores: int,
    india_peak_stores: int,
    release_year: int | None,
    age_years: float | None,
    limited_print: bool,
    price_premium_pct: float | None,
    tracked_low_india: float | None,
    cheaper_to_import: bool,
    best_india_price: float | None,
    import_landed_price: int | None,
    import_best_store: str | None,
    is_restocked: bool,
) -> list[str]:
    reasons: list[str] = []

    if tab == "restocked" and is_restocked:
        reasons.append(f"Back in stock ({india_buyable_stores} stores)")
    elif tier == "pre_owned_only":
        reasons.append("Pre-owned only in India")
    elif tier == "gone" or india_buyable_stores == 0:
        reasons.append("Sold out in India")
    elif tier == "restocked":
        reasons.append(f"Back in stock ({india_buyable_stores} stores)")
    elif platform == "SWITCH2" and tier == "low_supply":
        suffix = "store" if india_buyable_stores == 1 else "stores"
        reasons.append(f"{india_buyable_stores} India {suffix} left")
    elif tier == "vanishing":
        suffix = "store" if india_new_buyable == 1 else "stores"
        reasons.append(f"{india_new_buyable} India {suffix} left (NEW)")
    elif is_restocked:
        reasons.append(f"Back in stock ({india_buyable_stores} stores)")

    if india_peak_stores > india_buyable_stores and india_peak_stores >= 2:
        reasons.append(f"Peaked at {india_peak_stores} India stores")

    if india_oos_stores >= 1:
        suffix = "store" if india_oos_stores == 1 else "stores"
        reasons.append(f"OOS at {india_oos_stores} India {suffix}")

    if release_year is not None and age_years is not None:
        whole_years = int(age_years)
        if whole_years >= 1:
            reasons.append(f"Released {release_year} ({whole_years}y old)")
        else:
            reasons.append(f"Released {release_year}")

    if limited_print:
        reasons.append("Limited print")

    if price_premium_pct is not None and tracked_low_india is not None:
        reasons.append(f"⚠ +{round(price_premium_pct)}% above tracked low ({_format_inr(tracked_low_india)})")

    if cheaper_to_import and import_landed_price is not None and import_best_store:
        landed_str = _format_inr(import_landed_price)
        if best_india_price is not None:
            reasons.append(f"Cheaper to import: ~{landed_str} incl. 31% customs ({import_best_store})")
        else:
            reasons.append(f"Import fallback: ~{landed_str} incl. 31% customs ({import_best_store})")

    return reasons


def _scarcity_rank(row: dict[str, Any], tab: str) -> tuple[float, ...]:
    """Deterministic ordering key for sort='scarce' (higher = more scarce)."""
    tier = row["tier"]
    india_new = row["india_new_buyable"]
    india_buyable = row["india_buyable_stores"]
    oos = row["india_oos_stores"]
    depletion = max(0, row["india_peak_stores"] - india_buyable)
    age = row["age_years"] or 0.0
    limited = 1.0 if row["limited_print"] else 0.0

    if tab == "gone":
        return (
            float(row["india_ever_in_stock_stores"]),
            float(oos),
            float(row["india_peak_stores"]),
            age,
            limited,
        )

    if tab == "restocked":
        prev_min = row["india_min_stores_before_latest"]
        jump = india_buyable - (prev_min if prev_min is not None else 0)
        return (
            float(jump),
            float(india_buyable),
            float(oos),
            age,
            limited,
        )

    if tier == "pre_owned_only":
        tier_weight = 4.0
    elif tier == "vanishing" and india_new == 1:
        tier_weight = 3.0
    elif tier == "vanishing":
        tier_weight = 2.0
    elif tier == "low_supply" and india_buyable == 1:
        tier_weight = 2.5
    elif tier == "low_supply":
        tier_weight = 1.5
    elif tier == "restocked":
        tier_weight = 1.0
    else:
        tier_weight = 0.0

    return (
        tier_weight,
        float(depletion),
        float(oos),
        limited,
        age,
    )


def rarity(conn: sqlite3.Connection, query: RarityQuery | None = None) -> dict[str, Any]:
    """Compute Rarity Radar metrics, tab counts, and paginated rows."""
    q = query or RarityQuery()
    tab = q.normalized_tab()
    platform_filter = q.normalized_platform()
    sort_key = q.normalized_sort()
    direction = q.normalized_direction()
    limit = q.safe_limit()
    offset = q.safe_offset()
    search_term = q.search.strip().lower()

    abroad_ids = queries._abroad()
    has_release_date, has_publisher = _game_has_metadata_columns(conn)
    rd_col = "g.release_date" if has_release_date else "NULL AS release_date"
    pub_col = "g.publisher" if has_publisher else "NULL AS publisher"

    params: list[Any] = []
    if abroad_ids:
        ph = ", ".join("?" * len(abroad_ids))
        is_abroad_sql = f"CASE WHEN l.store_id IN ({ph}) THEN 1 ELSE 0 END"
        india_rs_sql = f"rs.store_id NOT IN ({ph})"
        india_store_sql = f"id NOT IN ({ph})"
        india_l_sql = f"l.store_id NOT IN ({ph})"
        params_abroad_latest = list(abroad_ids)
        params_abroad_fleet_rs = list(abroad_ids)
        params_abroad_fleet_store = list(abroad_ids)
        params_abroad_run_stock = list(abroad_ids)
        params_abroad_price_hist = list(abroad_ids)
    else:
        is_abroad_sql = "0"
        india_rs_sql = "1 = 1"
        india_store_sql = "1 = 1"
        india_l_sql = "1 = 1"
        params_abroad_latest = []
        params_abroad_fleet_rs = []
        params_abroad_fleet_store = []
        params_abroad_run_stock = []
        params_abroad_price_hist = []

    platform_where = ""
    platform_params: list[Any] = []
    if platform_filter:
        platform_where = "WHERE l.platform = ?"
        platform_params = [platform_filter]

    sql = f"""
        WITH latest_listings AS (
            SELECT
                l.id AS listing_id,
                g.canonical_title,
                l.platform,
                l.store_id,
                s.name AS store_name,
                l.condition,
                l.region,
                l.url,
                l.raw_title,
                latest.inr_price,
                {is_abroad_sql} AS is_abroad,
                CASE WHEN {queries._IN_STOCK} THEN 1 ELSE 0 END AS is_buyable,
                CASE WHEN {_OOS_LISTED} THEN 1 ELSE 0 END AS is_oos_listed,
                {rd_col},
                {pub_col},
                CASE WHEN {_LIMITED_PRINT_SQL} THEN 1 ELSE 0 END AS limited_print_hit
            FROM listing l
            JOIN store s ON s.id = l.store_id
            JOIN game g ON g.id = l.game_id
            JOIN price_point latest ON latest.id = {queries._LATEST_ID}
            {platform_where}
        ),
        game_store_current AS (
            SELECT
                canonical_title,
                platform,
                store_id,
                is_abroad,
                MAX(is_buyable) AS has_buyable,
                MAX(CASE WHEN is_buyable = 1 AND condition = 'NEW' THEN 1 ELSE 0 END) AS has_new_buyable,
                MAX(
                    CASE WHEN is_buyable = 1 AND condition = 'PRE_OWNED' THEN 1 ELSE 0 END
                ) AS has_used_buyable,
                MIN(CASE WHEN is_buyable = 1 AND condition = 'NEW' THEN inr_price END) AS min_new_price,
                MAX(is_oos_listed) AS has_oos_listed
            FROM latest_listings
            GROUP BY canonical_title, platform, store_id, is_abroad
        ),
        game_current_counts AS (
            SELECT
                canonical_title,
                platform,
                SUM(CASE WHEN is_abroad = 0 AND has_new_buyable = 1 THEN 1 ELSE 0 END) AS india_new_buyable,
                SUM(CASE WHEN is_abroad = 0 AND has_used_buyable = 1 THEN 1 ELSE 0 END) AS india_used_buyable,
                SUM(CASE WHEN is_abroad = 0 AND has_buyable = 1 THEN 1 ELSE 0 END) AS india_buyable_stores,
                SUM(
                    CASE WHEN is_abroad = 0 AND has_buyable = 0 AND has_oos_listed = 1 THEN 1 ELSE 0 END
                ) AS india_oos_stores,
                SUM(CASE WHEN is_abroad = 1 AND has_buyable = 1 THEN 1 ELSE 0 END) AS import_stores
            FROM game_store_current
            GROUP BY canonical_title, platform
        ),
        best_india AS (
            SELECT
                canonical_title,
                platform,
                MIN(inr_price) AS best_india_price,
                url AS best_india_url,
                store_name AS best_india_store,
                store_id AS best_india_store_id,
                condition AS best_india_condition,
                region AS best_india_region
            FROM latest_listings
            WHERE is_abroad = 0 AND is_buyable = 1 AND inr_price IS NOT NULL
            GROUP BY canonical_title, platform
        ),
        game_fair_counts AS (
            SELECT
                gsc.canonical_title,
                gsc.platform,
                SUM(
                    CASE
                        WHEN gsc.is_abroad = 0
                         AND gsc.has_new_buyable = 1
                         AND (
                             gsc.min_new_price IS NULL
                             OR bi.best_india_price IS NULL
                             OR gsc.min_new_price < MAX(bi.best_india_price * 2.0, 6000.0)
                         )
                        THEN 1 ELSE 0
                    END
                ) AS india_new_fair_buyable
            FROM game_store_current gsc
            LEFT JOIN best_india bi
              ON bi.canonical_title = gsc.canonical_title AND bi.platform = gsc.platform
            GROUP BY gsc.canonical_title, gsc.platform
        ),
        best_import AS (
            SELECT
                canonical_title,
                platform,
                MIN(inr_price) AS import_best_price,
                store_name AS import_best_store,
                url AS import_best_url
            FROM latest_listings
            WHERE is_abroad = 1 AND is_buyable = 1 AND inr_price IS NOT NULL
            GROUP BY canonical_title, platform
        ),
        game_meta AS (
            SELECT
                canonical_title,
                platform,
                MIN(release_date) AS release_date,
                MAX(publisher) AS publisher,
                MAX(limited_print_hit) AS limited_print,
                MIN(
                    (CASE WHEN condition = 'NEW' THEN '0' ELSE '1' END)
                    || printf('%05d', length(raw_title))
                    || raw_title
                ) AS ranked_title
            FROM latest_listings
            GROUP BY canonical_title, platform
        ),
        fleet_runs AS (
            SELECT rs.run_id
            FROM run_store rs
            WHERE rs.status = 'ok'
              AND {india_rs_sql}
            GROUP BY rs.run_id
            HAVING COUNT(DISTINCT rs.store_id) >= (
                SELECT CASE WHEN COUNT(*) >= 4 THEN COUNT(*) / 2 ELSE 1 END
                FROM store
                WHERE enabled = 1 AND {india_store_sql}
            )
            UNION
            SELECT r.id AS run_id
            FROM run r
            WHERE NOT EXISTS (SELECT 1 FROM run_store)
        ),
        latest_fleet AS (
            SELECT COALESCE(MAX(run_id), 0) AS max_run_id FROM fleet_runs
        ),
        india_run_stock AS (
            SELECT
                g.canonical_title,
                l.platform,
                pp.run_id,
                COUNT(DISTINCT CASE WHEN pp.in_stock = 1 THEN l.store_id END) AS in_stock_stores,
                CASE WHEN pp.run_id IN (SELECT run_id FROM fleet_runs) THEN 1 ELSE 0 END AS is_fleet_run
            FROM price_point pp
            JOIN listing l ON l.id = pp.listing_id
            JOIN game g ON g.id = l.game_id
            WHERE {india_l_sql}
              {"AND l.platform = ?" if platform_filter else ""}
            GROUP BY g.canonical_title, l.platform, pp.run_id
        ),
        india_run_agg AS (
            SELECT
                canonical_title,
                platform,
                MAX(in_stock_stores) AS india_peak_stores,
                MIN(
                    CASE
                        WHEN is_fleet_run = 1 AND run_id < (SELECT max_run_id FROM latest_fleet)
                        THEN in_stock_stores
                    END
                ) AS india_min_stores_before_latest
            FROM india_run_stock
            GROUP BY canonical_title, platform
        ),
        india_price_hist AS (
            SELECT
                g.canonical_title,
                l.platform,
                COUNT(DISTINCT l.store_id) AS india_ever_in_stock_stores,
                COUNT(
                    DISTINCT CASE WHEN pp.inr_price IS NOT NULL THEN l.store_id END
                ) AS india_in_stock_price_stores,
                MIN(pp.inr_price) AS tracked_low_india_all,
                MIN(CASE WHEN l.condition = 'NEW' THEN pp.inr_price END) AS tracked_low_india_new,
                MIN(CASE WHEN l.condition = 'PRE_OWNED' THEN pp.inr_price END) AS tracked_low_india_used
            FROM price_point pp
            JOIN listing l ON l.id = pp.listing_id
            JOIN game g ON g.id = l.game_id
            WHERE pp.in_stock = 1
              AND {india_l_sql}
              {"AND l.platform = ?" if platform_filter else ""}
            GROUP BY g.canonical_title, l.platform
        )
        SELECT
            c.canonical_title,
            c.platform,
            c.india_new_buyable,
            COALESCE(fc.india_new_fair_buyable, c.india_new_buyable) AS india_new_fair_buyable,
            c.india_used_buyable,
            c.india_buyable_stores,
            c.india_oos_stores,
            c.import_stores,
            bi.best_india_price,
            bi.best_india_url,
            bi.best_india_store,
            bi.best_india_store_id,
            bi.best_india_condition,
            bi.best_india_region,
            bm.import_best_price,
            bm.import_best_store,
            bm.import_best_url,
            m.release_date,
            m.publisher,
            m.limited_print,
            m.ranked_title,
            COALESCE(ra.india_peak_stores, 0) AS india_peak_stores,
            ra.india_min_stores_before_latest,
            COALESCE(ph.india_ever_in_stock_stores, 0) AS india_ever_in_stock_stores,
            COALESCE(ph.india_in_stock_price_stores, 0) AS india_in_stock_price_stores,
            ph.tracked_low_india_all,
            ph.tracked_low_india_new,
            ph.tracked_low_india_used
        FROM game_current_counts c
        JOIN game_meta m
          ON m.canonical_title = c.canonical_title AND m.platform = c.platform
        LEFT JOIN best_india bi
          ON bi.canonical_title = c.canonical_title AND bi.platform = c.platform
        LEFT JOIN game_fair_counts fc
          ON fc.canonical_title = c.canonical_title AND fc.platform = c.platform
        LEFT JOIN best_import bm
          ON bm.canonical_title = c.canonical_title AND bm.platform = c.platform
        LEFT JOIN india_run_agg ra
          ON ra.canonical_title = c.canonical_title AND ra.platform = c.platform
        LEFT JOIN india_price_hist ph
          ON ph.canonical_title = c.canonical_title AND ph.platform = c.platform
    """

    params = [
        *params_abroad_latest,
        *platform_params,
        *params_abroad_fleet_rs,
        *params_abroad_fleet_store,
        *params_abroad_run_stock,
        *platform_params,
        *params_abroad_price_hist,
        *platform_params,
    ]

    raw_rows = conn.execute(sql, params).fetchall()

    # Track dominant Switch 2 games so store-side Switch 1 misclassifications
    # (e.g. CeX listing Mario Kart World under Switch 1) don't false-positive as rare Switch 1 games.
    sw2_stores_by_title: dict[str, int] = {
        r["canonical_title"]: int(r["india_buyable_stores"] or 0)
        for r in raw_rows
        if r["platform"] == "SWITCH2"
    }
    if platform_filter == "SWITCH":
        for sw2_row in conn.execute(
            f"""
            SELECT g.canonical_title, COUNT(DISTINCT l.store_id) AS n
            FROM listing l
            JOIN store s ON s.id = l.store_id
            JOIN game g ON g.id = l.game_id
            JOIN price_point latest ON latest.id = {queries._LATEST_ID}
            WHERE l.platform = 'SWITCH2'
              AND {india_l_sql}
              AND {queries._IN_STOCK}
            GROUP BY g.canonical_title
            HAVING n >= 3
            """,
            params_abroad_latest,
        ).fetchall():
            sw2_stores_by_title[sw2_row["canonical_title"]] = int(sw2_row["n"] or 0)

    # Track buyable India store counts by (canonical_title, platform) so
    # Deluxe/Ultimate/Complete SKUs are skipped when the base game is widely available,
    # and track India-NEW token sets so Pre-Owned Only doesn't trigger when a NEW
    # sibling exists under a minor edition/publisher title difference.
    india_stores_by_key: dict[tuple[str, str], int] = {
        (r["canonical_title"], r["platform"]): int(r["india_buyable_stores"] or 0) for r in raw_rows
    }
    india_new_tokens_by_platform: dict[str, list[frozenset[str]]] = {"SWITCH": [], "SWITCH2": []}
    india_buyable_tokens_by_platform: dict[str, list[frozenset[str]]] = {"SWITCH": [], "SWITCH2": []}
    india_wide_tokens_by_platform: dict[str, list[frozenset[str]]] = {"SWITCH": [], "SWITCH2": []}
    for r in raw_rows:
        plausible = r["best_india_price"] is None or float(r["best_india_price"]) <= 12_000.0
        if not plausible or r["platform"] not in india_new_tokens_by_platform:
            continue
        toks = frozenset(str(r["canonical_title"]).split())
        if len(toks) < 2:
            continue
        if int(r["india_new_buyable"] or 0) >= 1:
            india_new_tokens_by_platform[r["platform"]].append(toks)
        if int(r["india_buyable_stores"] or 0) >= 1:
            india_buyable_tokens_by_platform[r["platform"]].append(toks)
        if int(r["india_buyable_stores"] or 0) >= 4:
            india_wide_tokens_by_platform[r["platform"]].append(toks)
    if platform_filter == "SWITCH":
        for sw2_title, sw2_n in sw2_stores_by_title.items():
            if sw2_n >= 4:
                toks = frozenset(sw2_title.split())
                if len(toks) >= 2:
                    india_wide_tokens_by_platform["SWITCH2"].append(toks)

    today = date.today()
    counts: dict[str, int] = {t: 0 for t in VALID_TABS}
    tab_rows: list[dict[str, Any]] = []

    for r in raw_rows:
        canonical_title: str = r["canonical_title"]
        ranked_title: str = r["ranked_title"] or ""
        title = ranked_title[6:] if len(ranked_title) > 6 else canonical_title

        if search_term and search_term not in title.lower() and search_term not in canonical_title.lower():
            continue

        # Skip collector's/packaging SKUs and Deluxe/Complete variants whose base game is widely available.
        if _COLLECTOR_SKU_RE.search(canonical_title):
            continue
        base_title = _base_title_without_edition(canonical_title)
        if base_title and india_stores_by_key.get((base_title, r["platform"]), 0) >= 3:
            continue

        platform: str = r["platform"]
        india_new_buyable = int(r["india_new_buyable"] or 0)
        india_new_fair_buyable = int(r["india_new_fair_buyable"] or 0)
        india_used_buyable = int(r["india_used_buyable"] or 0)
        india_buyable_stores = int(r["india_buyable_stores"] or 0)
        india_oos_stores = int(r["india_oos_stores"] or 0)
        import_stores = int(r["import_stores"] or 0)

        # Skip Switch 1 rows that are obvious store-side misclassifications of Switch 2 exclusives.
        sw2_count = sw2_stores_by_title.get(canonical_title, 0)
        if (
            platform == "SWITCH"
            and india_buyable_stores <= 1
            and (sw2_count >= 5 or (sw2_count >= 3 and r["release_date"] is None))
        ):
            continue
        # Skip SEO-tail / promo / code-in-box / truncated duplicates of widely available (>= 4 store) games.
        if india_buyable_stores <= 2 and _has_wide_india_sibling(
            canonical_title,
            platform,
            india_wide_tokens_by_platform,
            single_store_only=(india_buyable_stores == 1),
        ):
            continue
        # Also catch Switch 2 exclusives misfiled under Switch 1 with a
        # shortened title (e.g. CeX 'Devil May Cry 5').
        if (
            platform == "SWITCH"
            and india_buyable_stores <= 1
            and r["release_date"] is None
            and _has_wide_india_sibling(
                canonical_title,
                "SWITCH2",
                india_wide_tokens_by_platform,
                single_store_only=True,
            )
        ):
            continue
        india_peak_stores = int(r["india_peak_stores"] or 0)
        india_ever_in_stock_stores = int(r["india_ever_in_stock_stores"] or 0)
        india_in_stock_price_stores = int(r["india_in_stock_price_stores"] or 0)
        india_min_before_raw = r["india_min_stores_before_latest"]
        india_min_stores_before_latest: int | None = (
            int(india_min_before_raw) if india_min_before_raw is not None else None
        )

        best_india_price: float | None = r["best_india_price"]
        best_india_store_id: str | None = r["best_india_store_id"]
        best_india_condition: str | None = r["best_india_condition"]

        import_best_price: float | None = r["import_best_price"]
        import_landed_price: int | None = (
            round(import_best_price * IMPORT_CUSTOMS_MULTIPLIER) if import_best_price is not None else None
        )
        cheaper_to_import = bool(
            import_landed_price is not None
            and (best_india_price is None or import_landed_price < best_india_price)
        )

        release_date: str | None = r["release_date"]
        publisher: str | None = r["publisher"]
        limited_print = bool(r["limited_print"])
        release_year, age_years = _parse_release_age(release_date, today)

        # Condition-aware tracked low in India (falling back to overall India in-stock low).
        if best_india_condition == "NEW" and r["tracked_low_india_new"] is not None:
            tracked_low_india: float | None = r["tracked_low_india_new"]
        elif best_india_condition == "PRE_OWNED" and r["tracked_low_india_used"] is not None:
            tracked_low_india = r["tracked_low_india_used"]
        else:
            tracked_low_india = r["tracked_low_india_all"]

        # Price-premium / scalper guard (exclude single-store uncorroborated Amazon.in outliers).
        price_premium_pct: float | None = None
        is_uncorroborated_amazon = (
            best_india_store_id == "amazon_in"
            and india_buyable_stores == 1
            and india_in_stock_price_stores <= 1
            and india_oos_stores == 0
        )
        if (
            best_india_price is not None
            and tracked_low_india is not None
            and tracked_low_india > 0
            and not is_uncorroborated_amazon
        ):
            diff = best_india_price - tracked_low_india
            pct = (diff / tracked_low_india) * 100.0
            if pct >= 20.0 and diff >= 500.0:
                price_premium_pct = round(pct, 1)

        # Classification signals
        # Exclude absurd non-cartridge price outliers (> ₹12,000: console bundles, graded slabs,
        # third-party scalper stubs) from buyable rarity tabs.
        is_plausible_cart_price = best_india_price is None or best_india_price <= 12_000.0
        effective_new = min(india_new_buyable, india_new_fair_buyable)
        tight_new_supply = effective_new in (1, 2) or (effective_new == 3 and india_oos_stores >= 3)

        is_sw2 = platform == "SWITCH2"
        is_pre_owned_only = (
            (not is_sw2)
            and is_plausible_cart_price
            and india_new_buyable == 0
            and india_used_buyable >= 1
            and not _has_india_sibling(canonical_title, platform, india_new_tokens_by_platform)
        )

        age_corroborated = (
            age_years is not None
            and age_years >= 3.0
            and best_india_price is not None
            and best_india_price >= 1500.0
            and (import_stores >= 1 or best_india_price >= 1800.0 or _is_known_publisher(publisher))
        )
        has_corroborator = (
            india_oos_stores >= 1
            or india_peak_stores > india_buyable_stores
            or age_corroborated
            or limited_print
        )
        is_vanishing = (not is_sw2) and is_plausible_cart_price and tight_new_supply and has_corroborator
        is_notable = (
            _is_known_publisher(publisher)
            or (india_buyable_stores + india_oos_stores) >= 3
            or india_peak_stores >= 3
            or import_stores >= 2
            or limited_print
            or (best_india_price is not None and best_india_price >= 2500.0)
        )
        has_active_scarcity = (
            is_pre_owned_only or india_oos_stores >= 1 or india_peak_stores > india_buyable_stores
        )
        is_oop = (
            (not is_sw2)
            and is_plausible_cart_price
            and age_years is not None
            and age_years >= 3.0
            and india_buyable_stores >= 1
            and (effective_new <= 2 or (effective_new == 3 and india_oos_stores >= 3))
            and is_notable
            and has_active_scarcity
        )
        is_low_supply = (
            is_sw2
            and is_plausible_cart_price
            and india_buyable_stores in (1, 2)
            and (
                india_oos_stores >= 1
                or import_stores >= 1
                or (best_india_price is not None and best_india_price >= 2000.0)
            )
        )
        is_restocked = (
            india_buyable_stores >= 2
            and india_min_stores_before_latest is not None
            and india_min_stores_before_latest <= 1
        )
        is_gone = (
            india_buyable_stores == 0
            and india_ever_in_stock_stores >= 1
            and not _has_india_sibling(canonical_title, platform, india_buyable_tokens_by_platform)
        )
        is_buy_soon_active = (
            (is_vanishing or is_low_supply)
            and india_new_buyable >= 1
            and (india_oos_stores >= 1 or india_peak_stores > india_buyable_stores)
        )

        # Primary tier
        tier: str | None = None
        if is_sw2:
            if is_low_supply:
                tier = "low_supply"
            elif is_restocked:
                tier = "restocked"
            elif is_gone:
                tier = "gone"
        else:
            if is_pre_owned_only:
                tier = "pre_owned_only"
            elif is_vanishing:
                tier = "vanishing"
            elif is_restocked:
                tier = "restocked"
            elif is_gone:
                tier = "gone"

        in_tabs = {
            "buy_soon": is_buy_soon_active and is_notable,
            "pre_owned": is_pre_owned_only,
            "oop": is_oop,
            "restocked": is_restocked,
            "gone": is_gone,
            "low_supply": is_low_supply,
            "niche": (is_vanishing or is_low_supply) and not is_notable,
        }
        for tab_name, matches in in_tabs.items():
            if matches:
                counts[tab_name] += 1

        if not in_tabs[tab]:
            continue

        reasons = _build_reasons(
            tab=tab,
            tier=tier,
            platform=platform,
            india_new_buyable=india_new_buyable,
            india_buyable_stores=india_buyable_stores,
            india_oos_stores=india_oos_stores,
            india_peak_stores=india_peak_stores,
            release_year=release_year,
            age_years=age_years,
            limited_print=limited_print,
            price_premium_pct=price_premium_pct,
            tracked_low_india=tracked_low_india,
            cheaper_to_import=cheaper_to_import,
            best_india_price=best_india_price,
            import_landed_price=import_landed_price,
            import_best_store=r["import_best_store"],
            is_restocked=is_restocked,
        )

        tab_rows.append(
            {
                "game": canonical_title,
                "title": title,
                "platform": platform,
                "tier": tier,
                "reasons": reasons,
                "india_new_buyable": india_new_buyable,
                "india_used_buyable": india_used_buyable,
                "india_buyable_stores": india_buyable_stores,
                "india_oos_stores": india_oos_stores,
                "india_ever_in_stock_stores": india_ever_in_stock_stores,
                "india_peak_stores": india_peak_stores,
                "india_min_stores_before_latest": india_min_stores_before_latest,
                "best_india_price": best_india_price,
                "best_india_url": r["best_india_url"],
                "best_india_store": r["best_india_store"],
                "best_india_condition": best_india_condition,
                "best_india_region": r["best_india_region"],
                "tracked_low_india": tracked_low_india,
                "price_premium_pct": price_premium_pct,
                "import_stores": import_stores,
                "import_best_price": import_best_price,
                "import_landed_price": import_landed_price,
                "import_best_store": r["import_best_store"],
                "import_best_url": r["import_best_url"],
                "cheaper_to_import": cheaper_to_import,
                "release_date": release_date,
                "release_year": release_year,
                "age_years": age_years,
                "publisher": publisher,
                "limited_print": limited_print,
                "image_url": None,
            }
        )

    # Sort rows cleanly (keeping NULL prices/ages at the bottom in both directions).
    reverse = direction == "desc"
    if sort_key == "title":
        tab_rows.sort(key=lambda row: (row["title"].lower(), row["platform"]), reverse=reverse)
    elif sort_key == "price":

        def _price_val(row: dict[str, Any]) -> float | None:
            if row["best_india_price"] is not None:
                return float(row["best_india_price"])
            if row["import_landed_price"] is not None:
                return float(row["import_landed_price"])
            return None

        with_price = [row for row in tab_rows if _price_val(row) is not None]
        without_price = [row for row in tab_rows if _price_val(row) is None]
        with_price.sort(key=lambda row: (_price_val(row) or 0.0, row["title"].lower()), reverse=reverse)
        without_price.sort(key=lambda row: row["title"].lower())
        tab_rows = with_price + without_price
    elif sort_key == "age":
        with_age = [row for row in tab_rows if row["age_years"] is not None]
        without_age = [row for row in tab_rows if row["age_years"] is None]
        with_age.sort(
            key=lambda row: (float(row["age_years"] or 0.0), row["title"].lower()),
            reverse=reverse,
        )
        without_age.sort(key=lambda row: row["title"].lower())
        tab_rows = with_age + without_age
    else:
        tab_rows.sort(
            key=lambda row: (*_scarcity_rank(row, tab), row["title"].lower()),
            reverse=reverse,
        )

    total = len(tab_rows)
    page_rows = tab_rows[offset : offset + limit]

    images = _fetch_images(conn, [(row["game"], row["platform"]) for row in page_rows])
    for row in page_rows:
        row["image_url"] = images.get((row["game"], row["platform"]))

    return {
        "total": total,
        "counts": counts,
        "history_days": _history_days(conn),
        "offset": offset,
        "limit": limit,
        "rows": page_rows,
    }
