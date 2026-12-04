"""Grouping listings into games -- the cross-store matching pass.

Re-runnable by design: it reads only ``listing.raw_title``/``platform``/
``region``, which are already stored, and rewrites ``game`` and
``listing.game_id`` from scratch. Improving the key below therefore never
requires re-scraping a single shop -- the next pass simply re-groups history
that already exists.

The key is deliberately crude: ``normalise_title`` plus a short stop list.
A missed merge ("Zelda: Tears of the Kingdom" vs "The Legend of Zelda: Tears
of the Kingdom") costs one line in ``matches.local.json``; a WRONG merge would
put two different games' prices in one series and nothing would report it, so
the key errs on the side of splitting. That asymmetry is the same one
parse_price runs on: a missing answer is recoverable, a wrong one is not.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping

from switch_tracker import paths
from switch_tracker.core.models import Platform, ProductKind
from switch_tracker.core.parse import MARKS, classify, named_platform, normalise_title, platform_of

# Words that differ between shops' spellings of one game without changing which
# game it is. Region words are here because Play-Asia writes them into the
# title ("Asia English") where normalise_title only strips the parenthesised
# form; the region itself is never lost -- it is its own column on the listing.
#
# NOT "a"/"an": "Pokemon Legends Z-A" tokenises to "... z a", and dropping the
# "a" merges it with any "Legends Z". Single letters carry meaning in titles.
# "for" is here because normalise_title strips "Nintendo Switch 2" before its
# own "for nintendo" rule can fire, leaving "Mario Kart World for".
_STOPWORDS = frozenset(
    {
        "the",
        "of",
        "and",
        "for",
        "nintendo",
        "asia",
        "asian",
        "english",
        "chinese",
        "japanese",
        "eng",
        "version",
        "multi",
        "language",
        "pal",
        "ntsc",
        # Flipkart's "Nintendo Switch Games CD": the medium, never part of a name.
        "cd",
        # Amazon's catalogue notes, written outside brackets too: "Sonic Mania
        # Plus(tbd)", "Lego Worlds Nla" (no longer available).
        "tbd",
        "nla",
        # Italian "video game", on an Amazon import listing.
        "videogioco",
        # Shops' typos of the console (gameloot, mcubegames, live), and nistore's
        # "for Nintendo Switch Lite & OLED": what it runs on, not what it is.
        "nintedo",
        "ninteno",
        "nnintendo",
        "lite",
        "oled",
        "subtitle",
    }
)

# Flipkart (and some Amazon) titles are "Name | marketing | marketing ...", and
# the marketing differs per listing, so the whole title splits every game. The
# part before the first "|" is the name -- but Amazon also writes "Shinobi: Art
# of Vengeance | Deluxe Edition | Switch 2", where cutting at the "|" would merge
# the Deluxe with the Standard. So the head is used ONLY when the tail names no
# edition and none of these words or a number; otherwise the whole title is
# keyed as before. Unsure means split: a missed merge is an alias, a wrong one
# is silent.
VARIANT_WORDS = frozenset(
    {
        "deluxe", "definitive", "complete", "collector", "collectors", "limited", "special", "gold",
        "ultimate", "goty", "year", "anniversary", "bundle", "pack", "twin", "steelbook", "amiibo",
        "dlc", "season", "pass", "expansion", "royal", "remaster", "remastered", "hd", "trilogy",
        "collection", "directors", "cut", "plus", "launch", "chapter", "part", "episode", "volume",
        "vol", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii",
    }
)  # fmt: skip
_EDITION = re.compile(r"\bedition\b", re.IGNORECASE)

# Publisher names Amazon India prepends to the title. Stripped only at the START
# of the key, longest first, and only if a real title is left behind. Left out on
# purpose because titles genuinely begin with them: "sega" (Sega Genesis
# Classics), "capcom" (Capcom Fighting Collection), "konami" (Konami Collection),
# "namco" (Namco Museum), "ea" (EA Sports FC -- "electronic arts" is stripped,
# leaving "ea sports fc 25" as other shops write it).
# ponytail: hand-curated list; extend it from real splits seen in a run, or use
# matches.local.json aliases for one-offs.
_PUBLISHER_PREFIXES = sorted(
    (
        tuple(p.split())
        for p in (
            "warner bros interactive entertainment uk",
            "warner bros interactive entertainment",
            "warner bros interactive",
            "warner bros",
            "square enix",
            "bandai namco entertainment",
            "bandai namco",
            "u i entertainment",
            "ubisoft",
            "electronic arts",
        )
    ),
    key=len,
    reverse=True,
)

# Publishers Amazon also prepends, whose names real titles DO begin with ("Sega
# Genesis Classics", "Capcom Fighting Collection"). So these come off only when
# the rest is CONFIRMED: another listing on the same platform already keys to it
# ("Sega Sonic Forces" -> "sonic forces" because a shop sells "Sonic Forces").
# Every one of these was seen prepended on Amazon, live, or is the same kind.
_CONFIRMED_PREFIXES = sorted(
    (
        tuple(p.split())
        for p in (
            # Without "Games": normalise_title has already dropped that word, so
            # "Maximum Games Alfred Hitchcock" arrives here as "maximum alfred ...".
            "sega", "capcom", "konami", "atlus", "activision", "bandai", "namco", "koei tecmo",
            "thq nordic", "wb", "ubi soft", "fireshine", "2k", "rockstar", "maximum gaming",
            "maximum", "outright", "funbox media", "merge", "microids", "gearbox publishing",
            "nighthawk interactive", "fangamer", "tesura", "nis america", "marvelous", "xseed",
            "pqube", "deep silver", "plaion", "focus entertainment", "nacon", "bigben", "numskull",
            "limited run", "team17", "devolver digital", "astragon", "maximum entertainment",
            "secret mode", "blizzard", "just",  # "Just For Games 30 In 1 ...", "for" a stopword
            "ea sports", "mdm meridiem", "aksys", "planet entertainment", "rebellion",
        )
    ),
    key=len,
    reverse=True,
)  # fmt: skip

#: Unambiguous lexical & multi-char Roman numeral canonicalisations.
#: Single-letter numerals ("i", "v", "x") are deliberately excluded here because
#: they appear as real title letters ("Xenoblade Chronicles X", "Pokemon X",
#: "Sonic X Shadow"). "v"/"x" are folded only when data-confirmed in assign().
_WORD_ALIASES: dict[str, str] = {
    "brothers": "bros",
    "vol": "volume",
    "pt": "part",
    "remaster": "remastered",
    "collector": "collectors",
    "director": "directors",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "xi": "11",
    "xii": "12",
}
_CONFIRMED_ROMAN: dict[str, str] = {"v": "5", "x": "10"}
_BOUNDARY_TOKENS = frozenset({"i", "v", "x"})

#: Straight, curly (U+2019, which shops paste from Word) and backtick.
_APOSTROPHES = str.maketrans("", "", "'\u2019`")
#: Unicode dashes, multiplication signs, and bullets that act as word separators
#: ("Kingdom Hearts [I-III]"). Without mapping them to spaces before NFKD/ASCII
#: folding, they vanish and glue adjacent tokens together ("iiii").
_UNICODE_SEPARATORS = str.maketrans(
    {ch: " " for ch in "\u2012\u2013\u2014\u2015\u2212\u00d7\u00b7\u2022\uff5e~"}
)

#: Non-pipe SEO tails appended right after an explicit "Nintendo Switch [2]"
#: marker (hgworld, nistore, flipkart). Requires explicit "Nintendo Switch"
#: (never bare "Nintendo", which would cut "Nintendo Pokemon: Let's Go, Eevee!"),
#: a dash/colon separator, and a >= 3-word tail containing marketing copy.
_CONSOLE_TAIL = re.compile(
    r"^(?P<head>.+?\bnintendo\s+switch(?:\s*2)?(?:\s*,?\s*lite\s*(?:&|and)\s*oled)?(?:\s+game(?:s|\s*card|\s*cartridge)?)?)"
    r"\s*[-\u2013\u2014:]\s*(?P<tail>.+)$",
    re.IGNORECASE,
)
#: Comma-separated SEO tails appended right after an explicit Switch marker
#: (hgworld: "Animal Crossing New Horizons Switch 2 Edition Game Card, Nintendo Life Simulation, ..."
#: and "Tales of Graces f Remastered Nintendo Switch Game Action RPG, JRPG Adventure, ...").
_CONSOLE_COMMA_TAIL = re.compile(
    r"^(?P<head>.+?\b(?:nintendo\s+)?switch(?:\s*[12])?(?:\s+edition)?(?:\s+game(?:s|\s*card|\s*cartridge)?)?)"
    r"(?:\s+(?:action|adventure|jrpg|rpg|racing|platformer|simulation|puzzle|fighting|shooter|strategy|horror)){0,3}"
    r"\s*,\s*(?P<tail>.+)$",
    re.IGNORECASE,
)
_PLAIN_EDITION = re.compile(r"\b(?:standard|physical)\s+edition\b", re.IGNORECASE)


def _has_named_edition(text: str) -> bool:
    """True if text names a non-standard edition (ignoring 'Standard/Physical Edition')."""
    return bool(_EDITION.search(_PLAIN_EDITION.sub("", text)))


_MARKETING_CUES = re.compile(
    r"\b(best\s+price|fast\s+delivery|adventure|action[-\s]packed|multiplayer|shooter|platformer|"
    r"gameplay|experience|visuals|graphics|dive\s+into|high[-\s]octane|fast[-\s]paced|"
    r"open[-\s]world|ink[-\s]splashing|simulation|iconic|thrilling|immersive|controls|"
    r"next[-\s]generation|co[-\s]?op|family\s+fun|story[-\s]driven|classic\s+jrpg)\b",
    re.IGNORECASE,
)


def _words(text: str) -> list[str]:
    # Accents are FOLDED, not stripped: normalise_title drops non-ASCII, which
    # turned "Pokémon" into "pok mon" and split it from every shop that writes
    # "Pokemon". Apostrophes are removed outright for the same reason --
    # "Luigi's Mansion" must not become "luigi s mansion" beside "Luigis".
    separated = text.translate(MARKS).translate(_UNICODE_SEPARATORS)
    folded = unicodedata.normalize("NFKD", separated).encode("ascii", "ignore").decode()
    raw = [
        _WORD_ALIASES.get(w, w)
        for w in normalise_title(folded.translate(_APOSTROPHES)).split()
        if w not in _STOPWORDS
    ]
    # Short phrase canonicalisations that differ across stores without changing
    # the product ("code in a box" vs "code in box", "day 1" vs "day one").
    out: list[str] = []
    i = 0
    while i < len(raw):
        if raw[i : i + 4] == ["code", "in", "a", "box"]:
            out.extend(("code", "in", "box"))
            i += 4
        elif raw[i : i + 2] == ["day", "1"]:
            out.extend(("day", "one"))
            i += 2
        elif raw[i : i + 2] in (["pocket", "monsters"], ["pocket", "monster"]):
            out.append("pokemon")
            i += 2
        else:
            out.append(raw[i])
            i += 1
    return out


def _compound_sig(key: str) -> str:
    """Space-stripped signature for confirmed compound-word matching.

    Keeps boundaries around standalone digits and single-letter Roman numerals
    so e.g. "dragon quest i 2" can never collide with "dragon quest 3".
    """
    parts: list[str] = []
    for w in key.split():
        if w.isdigit() or w in _BOUNDARY_TOKENS:
            parts.append(f"|{w}|")
        else:
            parts.append(w)
    return "".join(parts)


_BRACKETED_SPECIAL_EDITION = re.compile(
    r"[(\[]\s*(?:deluxe|definitive|complete|collector['\u2019]?s?|steelbook|limited|ultimate|gold|goty|"
    r"special|launch|anniversary|royal)(?:\s+\w+)?\s+edition\s*[)\]]",
    re.IGNORECASE,
)
_EDITION_VARIANT_WORDS = frozenset(
    {
        "deluxe", "definitive", "complete", "collector", "collectors", "limited", "special",
        "gold", "ultimate", "goty", "anniversary", "bundle", "pack", "twin", "steelbook",
        "launch", "royal", "expansion", "trilogy",
    }
)  # fmt: skip
_PARTIAL_OR_BOX_CODE = re.compile(r"\b(includes?\s+only|code\s+in\s+(?:a\s+)?box)\b", re.IGNORECASE)
_LEADING_NSW_PREFIX = re.compile(r"^\s*nsw2?\b", re.IGNORECASE)


def _has_short_edition_segment(tail: str) -> bool:
    """True if any pipe segment looks like an actual edition/variant label rather than SEO spam."""
    for segment in tail.split("|"):
        words = _words(segment)
        if not words or len(words) > 3:
            continue
        if _EDITION.search(segment) or any(w in _EDITION_VARIANT_WORDS for w in words):
            return True
    return False


def _tail_is_marketing(tail: str, *, head_has_console: bool = False) -> bool:
    # When the console already terminated the title before "|", Flipkart and HG
    # World routinely pack multi-segment / comma-separated SEO blurbs after "|"
    # containing digits ("3D", "2021", "3 Full Games") or words like "remastered"
    # and "ultimate". Still keep short edition segments ("Deluxe Edition"),
    # partial-cart/code-in-a-box notes, and explicit bracketed special editions.
    if (
        head_has_console
        and not _BRACKETED_SPECIAL_EDITION.search(tail)
        and not _PARTIAL_OR_BOX_CODE.search(tail)
        and not _has_short_edition_segment(tail)
        and ("|" in tail or "," in tail or len(_words(tail)) >= 5)
    ):
        return True
    for segment in tail.split("|"):
        words = _words(segment)
        if _EDITION.search(segment) and words:  # "Deluxe Edition"; "Standard Edition" keys to nothing
            return False
        if any(w in VARIANT_WORDS or any(ch.isdigit() for ch in w) for w in words):
            return False
    return True


def _is_console_tail_pipe(title: str) -> bool:
    """True for HG World's 'Game Name | SEO blurb | ... | Nintendo Switch Game Cartridge'.

    Requires >= 2 pipes, a pure-console last segment (no game words left after
    normalisation), and middle segments that are marketing copy with no edition,
    variant, or partial-cart words.
    """
    parts = [p.strip() for p in title.split("|")]
    if len(parts) < 3:
        return False
    last = parts[-1]
    if platform_of(last) is Platform.UNKNOWN or _words(last):
        return False
    middle = " | ".join(parts[1:-1])
    if (
        _EDITION.search(middle)
        or _BRACKETED_SPECIAL_EDITION.search(middle)
        or _PARTIAL_OR_BOX_CODE.search(middle)
        or _has_short_edition_segment(middle)
    ):
        return False
    middle_words = _words(middle)
    if any(w in _EDITION_VARIANT_WORDS for w in middle_words):
        return False
    return bool(_MARKETING_CUES.search(middle))


def match_key(title: str) -> str:
    """The grouping key for one raw title. Empty means "cannot match"."""
    head, bar, tail = title.partition("|")
    # The head is the whole name only when it ENDS the name itself by naming the
    # console ("Neon White Nintendo Switch Games CD | ..."), as Flipkart's do.
    # "Fire Emblem | Engage" has no console before the bar: the tail is the
    # subtitle, and dropping it would merge Engage with Three Houses.
    # Play-Asia's leading "NSW™, NSW2™ Keylocker | Turn Based Cyberpunk Action"
    # puts the console at the START, so "|" is part of the game's real title.
    head_has_console = (
        bool(bar) and platform_of(head) is not Platform.UNKNOWN and not _LEADING_NSW_PREFIX.match(head)
    )
    words = _words(head) if head_has_console else []
    if not words or not _tail_is_marketing(tail, head_has_console=head_has_console):
        if bar and not head_has_console and _is_console_tail_pipe(title):
            words = _words(head) or _words(title)
        else:
            # Guarded non-pipe marketing tail after explicit Switch marker (dash/colon or comma).
            m = None if bar else (_CONSOLE_TAIL.match(title) or _CONSOLE_COMMA_TAIL.match(title))
            tail_text = m.group("tail") if m else ""
            tail_words = _words(tail_text) if m else []
            if (
                m
                and len(tail_words) >= 3
                and _MARKETING_CUES.search(tail_text)
                and not _has_named_edition(tail_text)
                and not _BRACKETED_SPECIAL_EDITION.search(tail_text)
                and not _PARTIAL_OR_BOX_CODE.search(tail_text)
                and not any(w in _EDITION_VARIANT_WORDS for w in tail_words)
            ):
                words = _words(m.group("head")) or _words(title)
            else:
                words = _words(title)
    for prefix in _PUBLISHER_PREFIXES:
        if tuple(words[: len(prefix)]) == prefix:
            rest = words[len(prefix) :]
            # Two words at least: one left over is a stub ("Ubisoft" -> "") or a
            # generic word ("Square Enix Collection" -> "collection") that two
            # different publishers' games would wrongly merge under.
            if len(rest) >= 2:
                words = rest
            break
    return " ".join(words)


def load_aliases() -> dict[str, str]:
    """``matches.local.json``: {"title as one shop writes it": "title to group it under"}.

    Both sides go through match_key, so a person can paste raw titles straight
    from the dashboard instead of having to know the key format. A corrupt
    file is ignored, as stores.local.json is: matching without aliases is
    degraded, not broken.
    """
    path = paths.matches_path()
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {match_key(k): match_key(v) for k, v in loaded.items() if isinstance(v, str) and match_key(v)}


_EXPLICIT_SWITCH_MARKER = re.compile(r"\b(?:nintendo\s+switch|switch|nsw)\b", re.IGNORECASE)


def platform_from_title(title: str, stored: str) -> str:
    """The platform a collection would store today. The title's console always
    wins at collection time (core/parse.py), so re-reading it here repairs rows
    saved under an older rule, e.g. Play-Asia's "NSW2™" before it was a Switch 2
    marker, with no re-scrape. A title naming no console keeps what was stored,
    because that came from a store hint or category this pass can't see.

    When a pipe-delimited SEO title already names Switch explicitly before the
    first "|" ("Bravely Default 2 Nintendo Switch | ... | Nintendo Switch 2 ..."),
    trust the head so Switch 2 keywords stuffed into SEO spam cannot reclassify
    a Switch 1 game. Bare "Nintendo" in the head ("Nintendo Mario Kart World |Switch 2|")
    is NOT enough to override an explicit Switch 2 marker in the tail.
    """
    head, bar, _ = title.partition("|")
    if bar and _EXPLICIT_SWITCH_MARKER.search(head):
        head_named = named_platform(head)
        if head_named is not None:
            return head_named.value
    named = named_platform(title)
    return named.value if named is not None else stored


def assign(
    listings: list[sqlite3.Row], aliases: Mapping[str, str] | None = None
) -> dict[int, tuple[str, str]]:
    """Listing id -> (game key, platform), for every listing that can be matched.

    Two merges on top of match_key, both CONFIRMED by the data rather than
    guessed: a publisher prefix comes off only if the rest is another listing's
    key, and keys made of the same words in another order ("FC 26 EA Sports",
    "EA Sports FC 26") become one. Anything less certain stays split, for
    check_data.py to list and an alias to settle.
    """
    aliases = aliases or {}
    # Count listings whose title EXPLICITLY names Switch 1 vs Switch 2 so
    # hint-only SWITCH listings (e.g. CeX India / Games The Shop filing a Switch 2
    # exclusive under Switch 1 with no console in the title) can be promoted to
    # SWITCH2 when >= 3 listings explicitly name SWITCH2 and 0 name SWITCH.
    explicit_sw1: Counter[str] = Counter()
    explicit_sw2: Counter[str] = Counter()
    row_keys: list[tuple[sqlite3.Row, str, Platform | None]] = []
    for row in listings:
        # Un-match legacy accessory/hardware rows saved before newer classify() rules.
        if classify(row["raw_title"], Platform.SWITCH, title=row["raw_title"]).kind in (
            ProductKind.ACCESSORY,
            ProductKind.HARDWARE,
        ):
            continue
        key = match_key(row["raw_title"])
        named = named_platform(row["raw_title"]) if key else None
        row_keys.append((row, key, named))
        if key:
            if named is Platform.SWITCH:
                explicit_sw1[key] += 1
            elif named is Platform.SWITCH2:
                explicit_sw2[key] += 1

    base: dict[int, tuple[str, str]] = {}
    for row, key, named in row_keys:
        platform = platform_from_title(row["raw_title"], row["platform"])
        if (
            platform == "SWITCH"
            and named is None
            and (
                (explicit_sw2[key] >= 3 and explicit_sw1[key] == 0)
                or (explicit_sw2[key] >= 10 and explicit_sw1[key] <= 1)
            )
        ):
            platform = "SWITCH2"
        # UNKNOWN platform is not a game we can compare; matching it would
        # group a PS5 title with its Switch namesake.
        if key and platform != "UNKNOWN":
            base[row["id"]] = (key, platform)
    known = set(base.values())

    def confirmed(key: str, platform: str) -> str:
        words = key.split()
        for prefix in _CONFIRMED_PREFIXES:
            if tuple(words[: len(prefix)]) == prefix:
                rest = " ".join(words[len(prefix) :])
                if (rest, platform) in known:
                    key = rest
                    words = key.split()
                    break
        # Fold ambiguous single-letter Roman numerals ("v" -> "5", "x" -> "10")
        # only when the Arabic counterpart already exists on the same platform.
        if any(w in _CONFIRMED_ROMAN for w in words):
            arabic = " ".join(_CONFIRMED_ROMAN.get(w, w) for w in words)
            if (arabic, platform) in known:
                return arabic
        return key

    stripped = {kp: confirmed(*kp) for kp in known}
    uses = Counter((stripped[kp], kp[1]) for kp in base.values())
    # "vs" is the one place word order IS the game: "Capcom vs SNK", "SNK vs Capcom".
    same_words: dict[tuple[str, frozenset[str]], list[str]] = defaultdict(list)
    for key, platform in set(uses):
        if "vs" not in key.split():
            same_words[(platform, frozenset(key.split()))].append(key)
    # The most-listed spelling names the group; ties go to the shorter, then A-Z.
    canonical = {
        (key, platform): min(keys, key=lambda k: (-uses[(k, platform)], len(k), k))
        for (platform, _), keys in same_words.items()
        for key in keys
    }

    # Confirmed compound-word collapse ("mario kart world" vs "mariokart world",
    # "pokemon legends z a" vs "pokemon legends za").
    post_word_uses: Counter[tuple[str, str]] = Counter()
    for kp, count in uses.items():
        post_word_uses[(canonical.get(kp, kp[0]), kp[1])] += count
    by_compound: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, platform in set(post_word_uses):
        by_compound[(platform, _compound_sig(key))].append(key)
    compound_canonical = {
        (key, platform): min(keys, key=lambda k: (-post_word_uses[(k, platform)], len(k), k))
        for (platform, _), keys in by_compound.items()
        if len(keys) > 1
        for key in keys
    }

    def final(key: str, platform: str) -> str:
        k = stripped.get((key, platform), key)
        k = canonical.get((k, platform), k)
        return compound_canonical.get((k, platform), k)

    out = {}
    for listing_id, (key, platform) in base.items():
        # An alias written against a raw title wins; its target joins the group
        # that title's own listings ended up in.
        target = aliases.get(key) or aliases.get(final(key, platform))
        out[listing_id] = (final(target, platform) if target else final(key, platform), platform)
    return out


def rematch(conn: sqlite3.Connection, aliases: Mapping[str, str] | None = None) -> int:
    """Recompute every listing's game. Returns how many listings were matched.

    One transaction: a dashboard reading mid-pass sees the old grouping or the
    new one, never half of each. Games left with no listing are deleted, so a
    key that improved does not leave its old spelling behind as an empty game.
    """
    listings = conn.execute("SELECT id, raw_title, platform, region FROM listing").fetchall()
    region_of = {row["id"]: row["region"] for row in listings}
    stored_platform = {row["id"]: row["platform"] for row in listings}
    assigned = assign(listings, aliases)
    keyed = [(lid, key, platform, region_of[lid]) for lid, (key, platform) in assigned.items()]
    relabelled = [
        (
            assigned[row["id"]][1]
            if row["id"] in assigned
            else platform_from_title(row["raw_title"], row["platform"]),
            row["id"],
        )
        for row in listings
        if (
            assigned[row["id"]][1]
            if row["id"] in assigned
            else platform_from_title(row["raw_title"], row["platform"])
        )
        != stored_platform[row["id"]]
    ]

    conn.execute("BEGIN")
    try:
        conn.executemany("UPDATE listing SET platform = ? WHERE id = ?", relabelled)
        # A key that disappears and whose listings ALL moved to one new key is
        # recorded, so a watch on it can follow. Split across several new keys
        # it is ambiguous, and no guess is recorded.
        new_of = {listing_id: key for listing_id, key, _, _ in keyed}
        moved: dict[tuple[str, str], set[str | None]] = {}
        for row in conn.execute(
            "SELECT l.id, g.canonical_title, g.platform FROM listing l JOIN game g ON g.id = l.game_id"
        ):
            moved.setdefault((row["canonical_title"], row["platform"]), set()).add(new_of.get(row["id"]))
        live = {(key, platform) for _, key, platform, _ in keyed}
        redirects = [
            (old, platform, next(iter(targets)))
            for (old, platform), targets in moved.items()
            if (old, platform) not in live and len(targets) == 1 and None not in targets
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO game_redirect (old_title, platform, new_title) VALUES (?, ?, ?)",
            redirects,
        )
        # Preserve any fetched cover_url, release_date, and publisher from a
        # disappearing game row onto the surviving merged game row(s) before
        # the empty rows are deleted below.
        old_covers: dict[tuple[str, str], str] = {}
        old_release_dates: dict[tuple[str, str], str] = {}
        old_publishers: dict[tuple[str, str], str] = {}
        for row in conn.execute(
            "SELECT canonical_title, platform, cover_url, release_date, publisher FROM game ORDER BY id"
        ):
            kp = (row["canonical_title"], row["platform"])
            if row["cover_url"] and row["cover_url"].strip():
                old_covers.setdefault(kp, row["cover_url"])
            if row["release_date"] and row["release_date"].strip():
                old_release_dates.setdefault(kp, row["release_date"])
            if row["publisher"] and row["publisher"].strip():
                old_publishers.setdefault(kp, row["publisher"])
        # A key in use again is its own game: a forwarding address left from an
        # earlier pass would send its watch to some other game's price.
        conn.executemany("DELETE FROM game_redirect WHERE old_title = ? AND platform = ?", live)
        conn.executemany(
            "INSERT OR IGNORE INTO game (canonical_title, platform, region) VALUES (?, ?, ?)",
            {(key, platform, region) for _, key, platform, region in keyed},
        )
        cover_backfills = [
            (old_covers[(old, platform)], new, platform)
            for old, platform, new in redirects
            if (old, platform) in old_covers
        ]
        if cover_backfills:
            conn.executemany(
                "UPDATE game SET cover_url = ? "
                "WHERE canonical_title = ? AND platform = ? "
                "  AND (cover_url IS NULL OR TRIM(cover_url) = '')",
                cover_backfills,
            )
        release_date_backfills = [
            (old_release_dates[(old, platform)], new, platform)
            for old, platform, new in redirects
            if (old, platform) in old_release_dates
        ]
        if release_date_backfills:
            conn.executemany(
                "UPDATE game SET release_date = ? "
                "WHERE canonical_title = ? AND platform = ? "
                "  AND (release_date IS NULL OR TRIM(release_date) = '')",
                release_date_backfills,
            )
        publisher_backfills = [
            (old_publishers[(old, platform)], new, platform)
            for old, platform, new in redirects
            if (old, platform) in old_publishers
        ]
        if publisher_backfills:
            conn.executemany(
                "UPDATE game SET publisher = ? "
                "WHERE canonical_title = ? AND platform = ? "
                "  AND (publisher IS NULL OR TRIM(publisher) = '')",
                publisher_backfills,
            )
        ids = {
            (r["canonical_title"], r["platform"], r["region"]): r["id"]
            for r in conn.execute("SELECT id, canonical_title, platform, region FROM game")
        }
        conn.execute("UPDATE listing SET game_id = NULL")
        conn.executemany(
            "UPDATE listing SET game_id = ? WHERE id = ?",
            [(ids[(key, platform, region)], listing_id) for listing_id, key, platform, region in keyed],
        )
        conn.execute(
            "DELETE FROM game WHERE id NOT IN (SELECT game_id FROM listing WHERE game_id IS NOT NULL)"
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(keyed)
