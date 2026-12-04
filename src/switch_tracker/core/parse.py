"""Price parsing, product classification, region and condition inference.

The regex sets and -- critically -- their ORDER matter: several of them encode
bugs that were found the hard way, and the comments explaining why are as
valuable as the patterns.
"""

from __future__ import annotations

import re
from math import isfinite

from switch_tracker.core.models import Classification, Condition, Platform, ProductKind, Region

# --------------------------------------------------------------------- prices

# Currency markers are removed BEFORE the non-numeric strip, and the order is
# the fix for a real defect: the period in "Rs." is inside the [^\d.,]
# allow-list, so if the non-numeric strip ran first the period would survive
# it and be read as a decimal point. That turned "Rs. 4499" into 0.4499 and
# "Rs. 4,499" into 4.499 --
# silently, with no error -- on any store that writes prices that way, which
# is common on Indian storefronts.
_CURRENCY_MARKER = re.compile(r"₹|\brs\.?|\binr\b", re.IGNORECASE)
# Take the first numeric token rather than stripping spaces and concatenating
# adjacent prices (e.g. "₹6,799.00 ₹6,999.00" in a single price container
# previously became "6799.006999.00" -> 6799.006999).
_FIRST_NUMERIC = re.compile(r"\d[\d.,]*")
# Mimics JavaScript's Number.parseFloat, which takes the longest valid numeric
# prefix and ignores the rest. Python's float() raises instead, so a value like
# "4.4.9" would become an exception where taking the prefix yields 4.4.
_FLOAT_PREFIX = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)")


def _parse_float_prefix(text: str) -> float | None:
    match = _FLOAT_PREFIX.match(text)
    if match is None:
        return None
    value = float(match.group(0))
    return value if isfinite(value) else None


def parse_price(raw: str | float | None) -> float | None:
    """Indian storefronts write prices about six different ways.

    "4,499.00", "Rs. 4499", "INR 4,499", "4.499,00".  Returns None rather than
    0 on failure -- zero is a real value and must not be invented.
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) if isfinite(raw) else None

    match = _FIRST_NUMERIC.search(_CURRENCY_MARKER.sub(" ", str(raw)))
    if match is None:
        return None
    cleaned = match.group(0)

    last_comma = cleaned.rfind(",")
    last_dot = cleaned.rfind(".")

    if last_dot == -1:
        # A comma with no decimal point anywhere in the string is ALWAYS a
        # thousands separator on these sites -- "3,599" is three thousand five
        # hundred ninety-nine, never 3.599.  Treating it as a decimal point
        # (the earlier "whichever separator is last wins" rule) silently
        # produced a price ~1000x too small for any whole-rupee price written
        # without a trailing ".00", which is the normal way to write one.
        normalised = cleaned.replace(",", "")
    elif last_comma > last_dot:
        # European: dots group thousands, the comma is the decimal point.
        # Only the FIRST comma is swapped, matching JavaScript's
        # String.replace with a string argument.
        normalised = cleaned.replace(".", "").replace(",", ".", 1)
    else:
        normalised = cleaned.replace(",", "")

    return _parse_float_prefix(normalised)


# The word boundaries on the letter markers are the whole point of this
# pattern. Without them "Rs" matched the "rs" INSIDE ordinary words, and the
# figure captured was whatever number happened to follow: "Mario Party
# Superstars 3 modes" priced at 3, "Warriors 4 player co-op" at 4. Every one of
# those is a plausible-looking price that is off by three orders of magnitude,
# written into price history with nothing reporting an error.
#
# ``₹`` needs no boundary -- it is not a word character, and it is the only
# marker that can safely sit flush against a digit.
#
# The digit group is deliberately stricter than the old ``[\d.,]+``: comma
# grouping with at most two decimals is how money is written, and it refuses
# the malformed runs a looser class would hand to the parser.
_RUPEE_FIGURE = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)


def first_rupee_price(text: str | None) -> float | None:
    """The first rupee figure in a blob of card text, or None.

    Layer 4 of the extraction ladder: reached only when a store's price
    SELECTOR matched nothing, so it is a safety net rather than the main path.

    Known limitation: "first" is literal. A card reading "MRP ₹5,999 ₹3,999"
    yields 5,999 -- the struck-through original, not what you would pay. Plain
    text cannot tell the two apart, which is exactly why the selector layer
    above prefers a sale-price selector where a store offers one (see
    GameLand's ``ins`` ordering in profiles.py).
    """
    if not text:
        return None
    match = _RUPEE_FIGURE.search(text)
    # Back through parse_price rather than a local float(): thousands
    # separators and the "Rs." decimal trap are already solved there, and two
    # parsers for one job drift apart. Note the capture group above is narrower
    # than parse_price accepts, so the European "4.499,00" form never reaches
    # it -- see the test that pins that.
    return parse_price(match.group(1)) if match else None


# ------------------------------------------------------------- classification


def _patterns(*sources: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(s, re.IGNORECASE) for s in sources)


# Anything matching these is not a cartridge, however loudly it says "Switch".
# Checked BEFORE the platform patterns, because "Nintendo Switch Console" and
# "Nintendo Switch Pro Controller" both contain the console's name and would
# otherwise sail straight through as games.
HARDWARE = _patterns(
    r"\bconsole\b",
    r"\b(oled|lite)\s*(model|console|edition)?\b",
    r"\bpro\s*controller\b",
    r"\bdock(ing)?\s*(station|set)?\b",
    r"\bhandheld\b.*\bsystem\b",
    # A console sold WITH a game: designinfo, live, "Nintendo Switch 2 Online
    # Game Bundled With Pokemon Pokopia" at Rs 59,999. "Bundled", not "bundle":
    # Flipkart writes "Classic JRPG Bundle with Six ... Titles" into a real game.
    r"\bbundled\s+with\b",
    # The console under its bare name, region notes at most: nekavo and nistore,
    # live, "Nintendo Switch 2"; Play-Asia "Nintendo Switch 2 (US)".
    r"^\s*nintendo\s+switch(\s*2)?\s*(\([^)]*\)\s*)*$",
)

ACCESSORY = _patterns(
    r"\b(carry(ing)?\s*)?case\b",
    r"\b(screen\s*)?protector\b",
    r"\btempered\s*glass\b",
    r"\b(grip|stand|holder|mount|strap|skin|sticker|decal)\b",
    r"\b(charg(er|ing)|cable|adapter|power\s*bank)\b",
    r"\b(head(set|phone)s?|earbuds?|ear\s*phones?)\b",
    r"\b(micro\s*)?sd\s*card\b",
    r"\bmemory\s*card\b",
    r"\bamiibo\b",
    r"\bsteering\s*wheel\b",
    r"\bthumb\s*(grip|stick)",
    r"\b(t[- ]?shirt|hoodie|mug|keychain|poster|figure|plush)\b",
    r"\bcontrollers?\b",
    r"\bcooling\s*pads?\b",
    # nekavo and nistore, live: "Nintendo Switch 2 Camera" and microSD Express cards.
    r"\bswitch\s*(2\s*)?camera\b",
    r"\bmicro\s*sd\b",
    # HG World is fetched unscoped (stores.py), and its "PXN 2119 Pro Flight
    # Simulator Joystick ... Nintendo Switch" came through as a game. Not
    # "throttle" (Full Throttle) or "mouse" (Mickey Mouse): game titles. Not
    # "gamepad" either: Flipkart's marketing writes "Gamepad Accessory" into
    # real game listings (Sonic x Shadow Generations, seen live).
    r"\b(joy\s*sticks?|hotas)\b",
    r"\b(arcade|fight(ing)?|flight)\s*sticks?\b",
    r"\bracing\s*wheels?\b",
    # Also HG World, live: a "Mini Projector ... Video Game For TV" and a
    # "Pokémon GO Plus | Auto-Catch Accessory". Named outright, because
    # "accessory" itself is in Flipkart's marketing for real games.
    r"\bprojectors?\b",
    r"\bpok[eé]\s*(mon\s*go|ball)\s*plus\b",
    # HG World, live: "HG WORLD Carry Travel Hard Shell Protective Bag - Switch"
    # and "Sportswear for N-S ... Gaming & Workout Apparel" (at Rs 0).
    r"\b(bag|pouch)\b",
    r"\b(apparel|sportswear)\b",
    # GreekSaturn, live: "Dragon Ball Z Kakarot Nintendo Switch Steelbook Brand
    # New Fast Ship No Game" -- empty steelbook/case sold without the cartridge.
    # Negative lookahead preserves titles like "No Game No Life".
    r"\bno\s+game\b(?!\s+no\s+life)",
    # Amazon.in, live: "SwitchDeck 4K HDMI KVM Switch by Sewell" (not a console).
    r"\b(?:kvm|hdmi)\s+(?:kvm\s+)?switch\b",
    # Play-Asia & other live feeds: screen films, guards, shell covers, card
    # cases, stick caps, kickstands, chargers, and promo/OST non-game items.
    # Specific multi-word phrases keep real games like "WWE 2K18 (No Art Cover)",
    # "Pocket Bravery", and "Stick Fight: The Game" as GAME.
    r"\bprotective\s+(?:filter|film|cover)s?\b",
    r"\bprotection\s+(?:film|cover)s?\b",
    r"\bprotect\s+separate\s+covers?\b",
    r"\bback\s+covers?\b",
    r"\bscreen\s+guards?\b",
    r"\bcard\s+(?:pockets?|pods?)\b",
    r"\b(?:fps|analog)\s+sticks?\b",
    r"\bkickstands?\b",
    r"\bmagnet\s+bumpers?\b",
    r"\brapid\s+charge\s+kits?\b",
    r"\brf\s+switch\b",
    r"\bslim\s+travel\b",
    r"\bost\s+cds?\b",
    r"\bpencil\s*(?:&|and)\s*sharpener\b",
    # Import accessories leaking onto the top of BEST PRICE ↑:
    # "Go-Tcha Classic Wristband Replacement", "Play Up Button Set for Nintendo
    # Switch", "Cyber Gadget Silicon Cover for Monster Ball Plus".
    r"\bwristbands?\b",
    r"\bbutton\s+sets?\b",
    r"\bsilicone?\s+covers?\b",
)

DIGITAL = _patterns(
    r"\b(digital|download)\s*(code|version|key)\b",
    r"\be[- ]?shop\b",
    r"\bgift\s*card\b",
    r"\bswitch\s*online\b",
    r"\bmembership\b",
    r"\bvoucher\b",
    r"\bseason\s*pass\b",
)

# Words that name the product in its NAME but are only marketing in a
# listing's tail -- checked against the part before the first "|" only. HG
# World, live: "Nintendo Switch Sports | ... | Joy-Con Compatible | ..." and
# "Overcooked All You Can Eat (Switch) | ... with All DLC Remastered" are games;
# "Nintendo Neon Red & Neon Blue Joy-Con (L-R)" is not.
HARDWARE_HEAD = _patterns(r"\bjoy[\s-]?cons?\b")
#: Not after "+": nistore's "Pokémon Violet + ... Bundle (Game+DLC)" is a game.
DIGITAL_HEAD = _patterns(r"(?<!\+)\bdlc\b")
#: A physical game that ALSO includes DLC says so: "Dying Light Platinum
#: Edition Switch Game Card, ... DLC Content" (HG World, live).
_PHYSICAL = re.compile(r"\b(game\s*card|cartridge|physical|game\s*cd)\b", re.IGNORECASE)
#: "Bayonetta 2 Nintendo Switch (Includes Bayonetta Digital Code)" -- nekavo,
#: live -- is the boxed game. What it includes is not what it is. Same for a
#: box list naming a game card: designinfo, live, "Nintendo Ring Fit Adventure
#: Switch Game (Motion controller + Gamecard)".
_INCLUDES = re.compile(r"\(\s*incl(udes?|uding)?\b[^)]*\)|\([^)]*\bgame\s*card\b[^)]*\)", re.IGNORECASE)
#: A title naming BOTH Lite and OLED lists what a game runs on: nistore, live,
#: "Mario Kart 8 Deluxe ... (Switch/Lite/OLED)", "Super Smash Bros Ultimate ...
#: for Switch Lite & OLED Consoles". A console names one model.
_COMPAT_MODELS = re.compile(r"\b(lite|oled)(\s*(model|console)s?)?\b", re.IGNORECASE)

# A repair/mod/installation service, not a physical product -- a listing like
# "Nintendo OLED game loading service" names the console and would otherwise
# sail through as a game, exactly as hardware and accessories would.
SERVICE = _patterns(
    r"\b(repair|installation|loading|jailbreak|unlock(ing)?|mod(ding)?|chip(ping)?|flash(ing)?)\s*service\b",
    r"\bgame\s*loading\s*service\b",
    r"\b(console\s*)?repair\b",
)

SWITCH2 = _patterns(
    r"switch\s*2\b", r"\bns2\b", r"\bnsw\s*2\b", r"\bswitch\s*two\b", r"\bnintendo\s*switch\s*2"
)
#: Play-Asia lists every console a cartridge runs on: "NSW™, NSW2™ Tales of
#: Vesperia" is a Switch game that also plays on a Switch 2, not a Switch 2 game.
_BOTH_SWITCHES = re.compile(r"\bnsw\b\W*,\s*nsw\s*2\b", re.IGNORECASE)
#: Trademark signs, read as spaces wherever a console or a title is read.
MARKS = str.maketrans("\u2122\u00ae\u00a9", "   ")

# Switch markers, loosest last.  "NS" and "NSW" are genuinely used by Indian
# importers in terse titles ("Hogwarts Legacy NSW"), which is exactly the case
# that made stores look empty before.
SWITCH = _patterns(r"\bnintendo\s*switch\b", r"\bnsw\b")
#: Checked only AFTER other consoles: a bare "switch" is also an ordinary word.
#: HG World, live: "The Crew 2 PS4 | ... | Seamless Switch | Online" came out
#: as a Switch game because "switch" was matched before "PS4" was looked for.
SWITCH_LOOSE = _patterns(r"\bswitch\b", r"\bns\b", r"\bnintendo\b")

# An explicit marker for a DIFFERENT console must beat store_hint.  A hint
# means "assume Switch when the text says nothing about a console", not
# "assume Switch even when the text names a different one".  Without this,
# any store with a SWITCH hint that also sells other consoles leaks every
# PS4/PS5/Xbox title through as a false Switch match.
OTHER_CONSOLE = _patterns(
    r"\bplay\s*station\s*[1-5]?\b",
    r"\bps[1-5]\b",
    r"\bps\s*vita\b",
    r"\bxbox\b",
    r"\bwii\s*u\b",
    r"\bwii\b",
    r"\b3ds\b",
    r"\bnintendo\s*ds\b",
    r"\bgame\s*boy\b",
    r"\bgamecube\b",
    r"\bsteam\s*key\b",
    r"\b(pc|windows)\s*(game|version)\b",
)

_WHITESPACE = re.compile(r"\s+")


def _any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(p.search(text) for p in patterns)


def named_platform(text: str) -> Platform | None:
    """The console the text names, UNKNOWN for another console, None for none."""
    # mcubegames, live: "Xenoblade Chronicles™ X ... Nintendo Switch™ 2 Edition"
    # was stored as Switch 1, because the "™" sits between "Switch" and "2".
    text = text.translate(MARKS)
    # Unless it also names the Switch 2 outright: "NSW™, NSW2™ Kuukiyomi 4 ...
    # Nintendo Switch 2 Edition+" is the Switch 2 Edition (Play-Asia, live).
    if _BOTH_SWITCHES.search(text) and not re.search(r"switch\s*2", text, re.IGNORECASE):
        return Platform.SWITCH
    if _any(SWITCH2, text):
        return Platform.SWITCH2
    if _any(SWITCH, text):
        return Platform.SWITCH
    # Text names a different console outright. This must win over the store's
    # hint, or a multi-platform retailer with a SWITCH hint leaks every
    # PS4/Xbox/etc. title through as a false Switch match.
    if _any(OTHER_CONSOLE, text):
        return Platform.UNKNOWN
    if _any(SWITCH_LOOSE, text):
        return Platform.SWITCH
    return None


def platform_of(text: str, hint: Platform | None = None) -> Platform:
    named = named_platform(text)
    if named is not None:
        return named
    # No console named at all. Trust the store's context if it has one -- a
    # title pulled from a Switch-games collection is a Switch game.
    return hint if hint is not None else Platform.UNKNOWN


def classify(context: str, store_hint: Platform | None = None, *, title: str | None = None) -> Classification:
    """Classify a listing from everything the store gives us.

    ``context`` should be title + product type + tags + categories +
    breadcrumbs.  Passing only the title is what made terse-titled stores
    report near-zero.

    ``title``, when given, is the ONLY text the exclusions (console, accessory,
    digital, service) are checked against; the platform still comes from the
    whole context. Tags and categories say what a product is compatible with,
    not what it is: consolegarage tags every Switch game "NINTENDO SWITCH OLED"
    and "SWITCH LITE", and checked against tags the console rule threw out 58 of
    its games -- Mario Kart 8 Deluxe among them. Leave it out (the browser
    stores, which have only a title) and the context is used, as before.

    ``store_hint`` lets a store known to contain only Switch games assert
    that, so "Hogwarts Legacy" in a "Switch Games" collection is kept instead
    of dropped for not naming its console.
    """
    text = _WHITESPACE.sub(" ", context)
    product = _INCLUDES.sub(" ", text if title is None else _WHITESPACE.sub(" ", title))
    if re.search(r"\blite\b", product, re.IGNORECASE) and re.search(r"\boled\b", product, re.IGNORECASE):
        product = _COMPAT_MODELS.sub(" ", product)
    head = product.split("|", 1)[0]

    # The platform the TITLE names wins over the categories: HG World files
    # "Super Smash Bros Ultimate for Nintendo Switch | ..." under a Switch 2
    # category. Only a title naming no console falls back to the context.
    named = named_platform(title) if title is not None else None
    platform = named if named is not None else platform_of(text, store_hint)

    # Order matters. Exclusions first, or hardware wins on a platform match.
    for kind, hit in (
        (ProductKind.SERVICE, _any(SERVICE, product)),
        (
            ProductKind.DIGITAL,
            _any(DIGITAL, product) or (_any(DIGITAL_HEAD, head) and not _PHYSICAL.search(product)),
        ),
        (ProductKind.HARDWARE, _any(HARDWARE, product) or _any(HARDWARE_HEAD, head)),
        (ProductKind.ACCESSORY, _any(ACCESSORY, product)),
    ):
        if hit:
            return Classification(platform, kind)

    if platform is Platform.UNKNOWN:
        return Classification(platform, ProductKind.UNKNOWN)

    # Platform is known and nothing excluded it. Treat as a game -- on a page
    # of Switch results that is overwhelmingly what a leftover row is.
    return Classification(platform, ProductKind.GAME)


def price_looks_wrong(inr: float, kind: ProductKind) -> bool:
    """Prices that make no sense for a cartridge.

    Not a hard reject -- it flags rows worth a look rather than silently
    dropping something real.
    """
    if kind is not ProductKind.GAME:
        return False
    return inr < 299 or inr > 12_000


# --------------------------------------------------------------------- region

REGION_RULES: tuple[tuple[re.Pattern[str], Region], ...] = (
    (re.compile(r"\b(asia|asian)\b.*\b(chinese|chs|cht|zh)\b|\bchinese\s*sub", re.I), Region.ASIA_ZH),
    (re.compile(r"\b(asia|asian)\b.*\b(english|eng|en)\b|\basia\s*english\b", re.I), Region.ASIA_EN),
    (re.compile(r"\b(jpn?|japan|japanese|nts-j)\b", re.I), Region.JP),
    (re.compile(r"\b(usa?|ntsc-u|north\s*america)\b", re.I), Region.US),
    (re.compile(r"\b(eu|pal|europe|uk)\b", re.I), Region.EU),
    (re.compile(r"\b(asia|asian)\b", re.I), Region.ASIA_EN),
)


def infer_region(title: str, store_default: Region) -> Region:
    for pattern, region in REGION_RULES:
        if pattern.search(title):
            return region
    return store_default


# ------------------------------------------------------------------ condition

# Real Indian retail categories say this outright -- one store's Store API
# returns a category literally named "Pre-Owned Games" on the listings that
# belong to it, which lands in the context the same way any other category
# name does.  Detecting it from that real per-listing text is why this needs
# no per-store config: a store's own tagging is the source of truth.
PRE_OWNED = _patterns(
    r"\bpre[- ]?owned\b",
    r"\bused\b",
    r"\brefurbished\b",
    r"\bopen\s*box\b",
    r"\bsecond[\s-]?hand\b",
    r"\brenewed\b",
)


def infer_condition(context: str) -> Condition:
    """Absent an explicit marker, a listing is assumed NEW.

    That is what a retail cartridge listing overwhelmingly is, and UNKNOWN as
    the default would make the filter useless on the vast majority of stores
    that never say "new" outright because there is nothing else it could be.
    """
    return Condition.PRE_OWNED if _any(PRE_OWNED, context) else Condition.NEW


# ---------------------------------------------------------------- title clean

NOISE = _patterns(
    r"\bnintendo\s*switch\s*[12]\b",
    r"\bnintendo\s*switch\b",
    r"\bswitch\s*[12]\b",
    r"\bswitch\b",
    r"\b(nsw\s*2|nsw|ns2|ns)\b",
    # The physical format, which is all a "game card" or a Switch 2 "game-key
    # card" says: Flipkart's "(Game-Key Card)" is the same box hadiro sells.
    # Before the "game" rule below, or "game card" leaves a stray "card".
    # Play-Asia, live: "Game Key Cart".
    r"\b(game[\s-]*)?key[\s-]*car[dt]\b",
    r"\bgame[\s-]*card\b",
    # Unbracketed "Cart Only" / "Game Only" (pnpgamesonline: "... - Used - Cart Only").
    # Before the "game"/"cart" rules below, or stripping those leaves a stray "only".
    r"\b(?:cart|cartridge|game)\s+only\b",
    r"\b(video\s*)?game(s)?\b",
    r"\b(cartridge|cart|physical|standard|edition|editon|edtion|edn)\b",
    r"\b(pre[- ]?owned|used|new|sealed|import|brand\s*new|open\s*box)\b",
    r"\bready\s+stock\b",
    r"\bfor\s+nintendo\b",
    # Inline ship-date tails appended outside brackets (pnpgamesonline, videogamesplus).
    # Accept plain whitespace too because matcher._words() folds Unicode dashes to spaces first.
    r"\bpre[-\s]?order(?:\s*[-\u2013\u2014:]\s*|\s+)estimated\s+ship\s+date\b.*$",
    r"\bback[-\s]?order(?:\s*[-\u2013\u2014:]\s*|\s+)shipping\s+week\b.*$",
)

_NON_ALNUM = re.compile(r"[^a-z0-9 ]")

#: Boutique physical-publisher / retailer-exclusive tags in brackets. Stripped
#: BEFORE NOISE so multi-word names like "[Premium Edition Games Series 2]" or
#: "(Limited Run Games)" don't leave fragments behind after NOISE removes
#: "edition" and "games".
_BOUTIQUE_BRACKET = re.compile(
    r"[(\[]\s*(?:"
    r"limited\s+run(?:\s+games?)?(?:\s*#?\d+)?"
    r"|lrg(?:\s*#?\d+)?"
    r"|red\s+art(?:\s+games?)?"
    r"|strictly\s+limited(?:\s+games?)?(?:\s*#?\d+)?"
    r"|slg(?:\s*#?\d+)?"
    r"|play\s+exclusives?"
    r"|vgny(?:\s+soft)?"
    r"|vgp\s+exclusive"
    r"|premium\s+edition\s+games?(?:\s+series\s*\d+)?"
    r")\s*[)\]]"
)

#: What a shop puts in brackets that is never the game's name: region, language
#: and store notes. Amazon, live: "Edition(tbd)", "(Replen)", "(CIB)", "(NA)",
#: "[AT-PEGI]", "UAE Version [video game]"; Play-Asia: "(Europe)". Only inside
#: brackets, because outside them some of these are real words ("Among Us").
#: Play-Asia, live: "(Korea)", "(MDE)", "[Best Price]"; Amazon "(Dates Tbd)".
_BRACKET_NOTES = frozenset(
    {
        "asia", "asian", "japan", "japanese", "jp", "jpn", "jpim", "asim", "euim", "usim", "ukim",
        "us", "usa", "na", "eu", "europe", "european", "uk", "korea", "korean", "mde", "mse",
        "english", "eng", "en", "chinese", "chs", "cht", "zh", "french", "multi", "multilingual",
        "language", "languages", "version", "ver", "import", "imported", "region", "free", "pal",
        "ntsc", "no", "tbd", "dates", "replen", "normal", "cib", "nla", "pegi", "esrb", "cero",
        "at", "uae", "pre", "order", "preorder", "best", "price", "exclusive", "video", "australia",
        "subs", "subtitle", "subtitles", "shipping", "release",
    }
)  # fmt: skip
_BRACKET = re.compile(r"[(\[]([^)\]]*)[)\]]")
#: Brackets that say nothing about WHICH product: what the box includes
#: ("(Includes Bayonetta Digital Code)", German "(inkl. SonarPen)", Amazon),
#: which cover art it has (Play-Asia, live: "(Cover - English)", "(French Cover)"),
#: parenthesised release years (Flipkart: "(2019)"), compatibility/shipping notes,
#: and "(Game Only)"/"(Cart Only)" (which arrive here as "( only)" after NOISE).
#: But NOT "(Includes only Borderlands 1 Full Game)" (gameloot, live): a partial
#: copy is less than the product, so it keeps its words and stays its own game.
_WHOLE_NOTE = re.compile(
    r"^\s*(incl(udes?|uding)?|inkl)\b(?!\s+only\b)"
    r"|\bcover\b"
    r"|^\s*revised(?:\s+\d+)?\s*$"
    r"|^\s*only\s*$"
    r"|^\s*20[12]\d\s*$"
)
_BRACKET_NOTE_PHRASES = (
    re.compile(r"\bplays?\s+in\s+english\b"),
    re.compile(r"\b(?:for[\s,/]+)?(?:(?:switch(?:\s*2)?|lite|oled|vr)[\s,/]+)*compatible\b"),
    re.compile(r"\bshipping\s+within\s+\d+\s+days?\b"),
    re.compile(r"\bback[-\s]?order\b.*$"),
)


def _bracket_words(match: re.Match[str]) -> str:
    # The words in a bracket are KEPT, except its notes: "[Definitive Edition]"
    # and "(Boxed Code)" are the product, and deleting brackets wholesale keyed
    # Play-Asia's "[Deluxe Edition]" the same as the standard game.
    inside = match.group(1)
    if _WHOLE_NOTE.search(inside):
        return " "
    for phrase in _BRACKET_NOTE_PHRASES:
        inside = phrase.sub(" ", inside)
    return " " + " ".join(w for w in re.split(r"[^a-z0-9]+", inside) if w and w not in _BRACKET_NOTES) + " "


def normalise_title(title: str) -> str:
    """Crude normalisation; the matcher's first pass."""
    text = title.lower()
    text = _BOUTIQUE_BRACKET.sub(" ", text)
    # Console, format and condition words go FIRST, while "pre-owned" is still
    # one phrase: split inside "(Pre-owned)" it left a stray "owned" that made
    # every used copy at gameloot its own game (a home run, live).
    for pattern in NOISE:
        text = pattern.sub(" ", text)
    text = _BRACKET.sub(_bracket_words, text)
    text = _NON_ALNUM.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()
