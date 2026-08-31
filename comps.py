# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "pytest"]
# ///
"""What are comparable rentals asking near a given address?

Plain-language summary:

  1. Turns a street address into a map point and a Kijiji region (Toronto, Peel,
     York, Halton, Durham or Hamilton) using the free OpenStreetMap lookup.
  2. Downloads that region's whole long-term-rental feed once a day and saves
     every page, so later questions about the same day cost nothing.
  3. Keeps only genuinely comparable ads: same kind of unit, same bedroom count,
     within a few kilometres, posted recently.
  4. Writes an analysis — headline numbers, a histogram, a "what if we widen the
     net" table, the comps themselves, and the ads it could not classify.

Usage:
    uv run comps.py --address "14 Butty Place, Hamilton, ON" --beds 3 --class whole
    uv run comps.py fetch --regions toronto        # just download the feed
    uv run comps.py --address "..." --beds 2 --class apartment --date 2026-08-30
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import math
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
RAW_DIR = HERE / "data" / "raw"
COMPS_DIR = HERE / "comps"
SITE_DATA_DIR = HERE / "site" / "data"
GEOCACHE_PATH = HERE / "data" / "geocache.json"

CONFIG = {
    "RADIUS_KM": 3.0,          # how far "nearby" reaches, by default
    "BEDS_SLACK": 0,
    "MAX_AGE_DAYS": 45,        # older than this is a stale ad, not a comp
    "SLEEP": 1.5,              # seconds between feed pages, to be polite
    "GEO_SLEEP": 1.1,          # Nominatim asks for >= 1 s between requests
    "BIN": 200,                # histogram bin width, dollars
    "MIN_COMPS": 5,            # below this the headline says the answer is thin
    "MIN_RENT": 400,           # under this it is a room-share teaser or a typo
    "MAX_RENT": 20000,         # over this it is a whole building or a typo
    "MAX_BAR": 40,             # widest histogram bar before we scale it down
    # What a month of each utility costs when the ad says it is NOT included.
    # Figures carried over from the Hamilton house-hunt tracker.
    "UTILITY_COST": {"heat": 90, "hydro": 110, "water": 40, "internet": 70},
    "SENSITIVITY_RADII": [1.0, 2.0, 3.0, 5.0],
    "PAGE_MARGIN": 5,          # extra pages allowed past the arithmetic estimate
    "MAX_PAGES": 100,          # Kijiji stops paging here: page 101 repeats page 100
    "TABLE_ROWS": 40,          # most rows a markdown table prints; the CSV keeps all
}

# Kijiji long-term-rental feeds (category c37). Ids verified live 2026-08-30.
REGIONS = {
    "toronto":  {"slug": "city-of-toronto",          "id": "l1700273", "label": "City of Toronto"},
    "peel":     {"slug": "mississauga-peel-region",  "id": "l1700276", "label": "Mississauga / Peel"},
    "york":     {"slug": "markham-york-region",      "id": "l1700274", "label": "Markham / York"},
    "halton":   {"slug": "oakville-halton-region",   "id": "l1700277", "label": "Oakville / Halton"},
    "durham":   {"slug": "oshawa-durham-region",     "id": "l1700275", "label": "Oshawa / Durham"},
    "hamilton": {"slug": "hamilton",                 "id": "l80014",   "label": "Hamilton"},
    "gta":      {"slug": "toronto-gta",              "id": "l1700272", "label": "Toronto GTA (umbrella)"},
}

# Which regions touch which, and on WHICH SIDE, for the "your address is near the
# edge" hint. The side matters: 100 Queen St W is a kilometre from the south edge
# of the Toronto feed, but the other side of that edge is Lake Ontario, so there
# is no neighbouring feed to suggest.
EDGE_NEIGHBOURS = {
    "toronto":  {"north": ["york"], "west": ["peel"], "east": ["durham"], "south": []},
    "peel":     {"north": [], "west": ["halton"], "east": ["toronto", "york"], "south": []},
    "york":     {"north": [], "west": ["peel"], "east": ["durham"], "south": ["toronto"]},
    "halton":   {"north": [], "west": ["hamilton"], "east": ["peel"], "south": []},
    "durham":   {"north": [], "west": ["toronto", "york"], "east": [], "south": []},
    "hamilton": {"north": ["halton"], "west": [], "east": ["halton"], "south": []},
    "gta":      {},
}
ADJACENT = {region: sorted({n for names in sides.values() for n in names})
            for region, sides in EDGE_NEIGHBOURS.items()}

# The geocoder answers with a city or a county; each maps to one feed.
CITY_TO_REGION = {"toronto": "toronto", "hamilton": "hamilton"}
COUNTY_TO_REGION = {
    "peel region": "peel", "york region": "york", "halton region": "halton",
    "durham region": "durham", "regional municipality of peel": "peel",
    "regional municipality of york": "york", "regional municipality of halton": "halton",
    "regional municipality of durham": "durham",
}

# Amalgamated towns the geocoder does not know by name; retry as the city.
TOWN_SWAP = {
    "dundas": "Hamilton", "ancaster": "Hamilton", "stoney creek": "Hamilton",
    "waterdown": "Hamilton", "flamborough": "Hamilton", "binbrook": "Hamilton",
    "scarborough": "Toronto", "etobicoke": "Toronto", "north york": "Toronto",
    "east york": "Toronto", "weston": "Toronto", "leaside": "Toronto",
    "thornhill": "Vaughan", "malton": "Mississauga", "streetsville": "Mississauga",
    "port credit": "Mississauga", "unionville": "Markham",
}

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"),
    "Accept-Language": "en-CA,en;q=0.9",
}
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_UA = "rental-comps/0.1 (+https://github.com/pavlovs-dogs/rental-comps)"

NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json"[^>]*>(.*?)</script>', re.S)

# Kijiji's own unit-type values -> our four classes.
UNITTYPE_CLASS = {
    "house": "whole", "townhouse": "whole", "duplex-triplex": "whole",
    "apartment": "apartment", "condo": "apartment",
    "basement-apartment": "split",
}
CLASSES = ("whole", "apartment", "split", "shared", "unknown")


class CompsError(Exception):
    """Something the user has to fix — printed plainly, no traceback."""


# ---------------------------------------------------------------- small helpers

def _today(today=None) -> datetime.date:
    return today or datetime.date.today()


def _num(value):
    """Best-effort float from '2', '1.5', '', None."""
    if value in (None, "", "Not Available"):
        return None
    try:
        return float(str(value).split(",")[0])
    except ValueError:
        return None


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance in kilometres."""
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ----------------------------------------------------------------------- parsing

def extract_state(html: str) -> dict:
    """Pull Kijiji's Apollo cache out of a search-results page."""
    match = NEXT_DATA_RE.search(html)
    if not match:
        raise CompsError("no __NEXT_DATA__ block on the page")
    return json.loads(match.group(1))["props"]["pageProps"]["__APOLLO_STATE__"]


def _srp(state: dict):
    """The search-results-page entry of the Apollo cache: (key, value)."""
    root = state.get("ROOT_QUERY", {})
    for key, value in root.items():
        if key.startswith("searchResultsPageByUrl"):
            return key, value
    raise CompsError("no search results in the page data")


def slim_state(state: dict, limit: int | None = None) -> dict:
    """Cut the Apollo cache down to what we actually read.

    A full page is about 1 MB, nearly all of it images, seller blurbs and
    unrelated cached queries. The slim copy keeps the same *shape* (so parse()
    reads a saved page exactly as it reads a live one) but only the listings we
    asked for and the neighbourhood records they point at.
    """
    key, srp = _srp(state)
    results = srp.get("results") or {}
    main_key = next((k for k in results if k.startswith("mainListings")), None)
    refs = list(results.get(main_key) or []) if main_key else []
    if limit is not None:
        refs = refs[:limit]

    slim_srp = {"__typename": srp.get("__typename"),
                "pagination": srp.get("pagination"),
                "results": {main_key or "mainListings": refs} if main_key or refs else None}
    out = {"ROOT_QUERY": {key: slim_srp}}
    for ref in refs:
        name = ref["__ref"]
        listing = state.get(name)
        if listing is None:
            continue
        out[name] = listing
        hood = (listing.get("location") or {}).get("neighbourhoodInfo") or {}
        if hood.get("__ref") and hood["__ref"] in state:
            out[hood["__ref"]] = state[hood["__ref"]]
    return out


def attr(listing: dict, name: str):
    """One of Kijiji's per-ad attributes, e.g. numberbedrooms, by canonical name."""
    for item in (listing.get("attributes") or {}).get("all", []):
        if item.get("canonicalName") == name:
            return ",".join(item.get("canonicalValues") or []) or None
    return None


def parse(state: dict) -> tuple[list[dict], dict]:
    """One saved (or live) page -> (flat listing records, pagination block)."""
    _, srp = _srp(state)
    results = srp.get("results") or {}
    main_key = next((k for k in results if k.startswith("mainListings")), None)
    refs = results.get(main_key) or [] if main_key else []

    rows = []
    for ref in refs:
        listing = state.get(ref["__ref"])
        if not listing:
            continue
        price = listing.get("price") or {}
        loc = listing.get("location") or {}
        coords = loc.get("coordinates") or {}
        hood_ref = (loc.get("neighbourhoodInfo") or {}).get("__ref", "")
        hood = state.get(hood_ref) or {}
        amount = price.get("amount")
        rows.append({
            "id": listing.get("id"),
            "title": listing.get("title") or "",
            "description": listing.get("description") or "",
            "rent": (amount / 100) if isinstance(amount, (int, float)) else None,
            "beds_raw": attr(listing, "numberbedrooms"),
            "baths_raw": attr(listing, "numberbathrooms"),
            "sqft": _num(attr(listing, "areainfeet")),
            "unittype": attr(listing, "unittype"),
            "heat": attr(listing, "heat"),
            "hydro": attr(listing, "hydro"),
            "water": attr(listing, "water"),
            "internet": attr(listing, "internet"),
            "laundry_in_unit": attr(listing, "laundryinunit"),
            "laundry_in_building": attr(listing, "laundryinbuilding"),
            "parking": attr(listing, "numberparkingspots"),
            "yard": attr(listing, "yard"),
            "furnished": attr(listing, "furnished"),
            "pets": attr(listing, "petsallowed"),
            "available": attr(listing, "dateavailable"),
            "by": attr(listing, "forrentbyhousing"),
            "neighbourhood": hood.get("name"),
            "address": loc.get("address"),
            "lat": coords.get("latitude"),
            "lon": coords.get("longitude"),
            "posted": listing.get("activationDate"),
            "bumped": listing.get("sortingDate"),
            "url": listing.get("url"),
        })
    return rows, (srp.get("pagination") or {})


# --------------------------------------------------------- address -> map point

HOUSE_NUMBER_RE = re.compile(r"^\s*\d+[a-zA-Z]?\s*(-\s*)?")


def address_variants(address: str) -> list[tuple[str, bool]]:
    """The queries to try, in order, as (query, is_approximate).

    Two known misses, both verified live: the geocoder does not know the
    amalgamated towns by name ("201 Melville Street, Dundas, ON" finds nothing,
    the same street "…, Hamilton, ON" is found), and it sometimes has the street
    but not the house number. So: as typed, then with the town swapped for its
    city, then the same two without the house number (flagged approximate).
    """
    out, seen = [], set()

    def add(query, approx):
        key = query.strip().lower()
        if query.strip() and key not in seen:
            seen.add(key)
            out.append((query.strip(), approx))

    swapped = None
    for town in sorted(TOWN_SWAP, key=len, reverse=True):
        if re.search(rf"\b{re.escape(town)}\b", address, re.I):
            swapped = re.sub(rf"\b{re.escape(town)}\b", TOWN_SWAP[town], address, flags=re.I)
            break

    add(address, False)
    if swapped:
        add(swapped, False)
    add(HOUSE_NUMBER_RE.sub("", address), True)
    if swapped:
        add(HOUSE_NUMBER_RE.sub("", swapped), True)
    return out


def _nominatim(query: str, session=None) -> list[dict]:
    """One OpenStreetMap lookup. Isolated so the tests can hand in canned replies."""
    import requests
    session = session or requests.Session()
    resp = session.get(NOMINATIM_URL,
                       params={"q": query, "format": "json", "limit": 1,
                               "countrycodes": "ca", "addressdetails": 1},
                       headers={"User-Agent": NOMINATIM_UA}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def load_geocache(path=GEOCACHE_PATH) -> dict:
    if pathlib.Path(path).exists():
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    return {}


def save_geocache(cache: dict, path=GEOCACHE_PATH):
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(path).write_text(json.dumps(cache, indent=1, ensure_ascii=False),
                                  encoding="utf-8")


def geocode(address: str, fetcher=None, cache=None, sleep=None) -> dict:
    """Address -> {lat, lon, address (the parts), query, approximate}.

    Answers are cached by address, so asking about the same place twice costs
    one lookup ever.
    """
    fetcher = fetcher or _nominatim
    sleep = CONFIG["GEO_SLEEP"] if sleep is None else sleep
    key = address.strip().lower()
    if cache is not None and key in cache:
        return cache[key]

    tried = []
    for query, approximate in address_variants(address):
        tried.append(query)
        results = fetcher(query) or []
        if results:
            hit = results[0]
            found = {"lat": float(hit["lat"]), "lon": float(hit["lon"]),
                     "address": hit.get("address") or {},
                     "display_name": hit.get("display_name", ""),
                     "query": query, "approximate": approximate}
            if cache is not None:
                cache[key] = found
            return found
        time.sleep(sleep)
    raise CompsError(
        "could not find that address. Tried:\n  " + "\n  ".join(tried) +
        "\nGive the map point yourself instead, e.g.\n"
        "  --near 43.6534,-79.3839 --regions toronto")


def route(geo: dict) -> str:
    """Which Kijiji feed covers this point, from the geocoder's own city/county."""
    parts = geo.get("address") or {}
    city = (parts.get("city") or parts.get("town") or parts.get("municipality")
            or parts.get("village") or "").strip().lower()
    county = (parts.get("county") or "").strip().lower()
    if city in CITY_TO_REGION:
        return CITY_TO_REGION[city]
    if county in COUNTY_TO_REGION:
        return COUNTY_TO_REGION[county]
    found = ", ".join(f"{k}={v}" for k, v in
                      (("city", parts.get("city") or parts.get("town") or "-"),
                       ("county", parts.get("county") or "-")))
    raise CompsError(
        f"that address is outside the six regions this tool knows ({found}).\n"
        f"Name the feed yourself, e.g. --regions {'|'.join(k for k in REGIONS if k != 'gta')}")


# ------------------------------------------------------------------ classifying

# Words that make an ad a *room* rather than a unit. A shared ad is never a comp
# for anything, so the strong forms override even Kijiji's own unit type — plenty
# of room-shares are filed under "apartment".
_SHARED_CORE = (
    r"\brooms?\s+(for\s+rent|available|to\s+rent)\b|\broom\s+rental\b|\broommates?\b|\broom[- ]mate\b"
    r"|\bprivate\s+room\b|\bshared\s+room\b|\broom\s+in\s+an?\s*(shared|house|apartment|condo|unit)"
    r"|\bshared\s+(accommodation|housing|living|kitchen|bathroom|washroom|house|apartment|unit)\b"
    r"|\bper\s+room\b|\beach\s+room\b|\bfurnished\s+room\b")
SHARED_RE = re.compile(_SHARED_CORE, re.I)
# Extra forms that are only trustworthy in a TITLE — a whole-house description
# mentions "master bedroom" all the time, but a title that leads with it is
# renting that one room.
SHARED_TITLE_RE = re.compile(
    _SHARED_CORE + r"|\bmaster\s+bedroom\b|\bbedroom\s+for\s+rent\b", re.I)
# Per-room pricing anywhere in the ad settles it too, even when the poster filed
# the ad as a "house": a student house advertising "3 rooms from $600" is renting
# rooms, and its $600 would drag a whole-house median down by a thousand dollars.
SHARED_PRICING_RE = re.compile(
    r"\brooms?\s+(are\s+|is\s+)?available\b|\bper\s+room\b|\beach\s+room\b"
    r"|\bstudent\s+housing\b|\brooms?\s+for\s+rent\b|\broommates?\b"
    r"|\bshared\s+(accommodation|housing|kitchen|bathroom|washroom)\b", re.I)

# Split units — a slice of somebody's house. Every pattern needs the word to be
# the SUBJECT of the ad: "basement apartment for rent" is a split unit, while
# "finished basement", "basement laundry" and "with basement" describe a whole
# house and must not match.
SPLIT_RE = re.compile(
    r"\bbasement\s+(apartment|apt|unit|suite|studio|bachelor|flat|for\s+rent|rental|available)"
    r"|\b(bedroom|bed|br|bdrm)\s+basement\b"
    r"|\bwalk[- ]?out\s+basement\s+(apartment|unit|suite)\b"
    r"|\b(lower|upper)\s+(level|unit|apartment|apt|suite|floor)\b"
    r"|\bmain\s+floor\s+(unit|apartment|apt|suite|for\s+rent|rental|available)\b"
    r"|\b(second|2nd|third|3rd)\s+floor\s+(unit|apartment|apt|suite)\b"
    r"|\bunit\s+[ab]\b",
    re.I)

# How agents write a split unit in an MLS-syndicated TITLE: "BASEMENT - 15 Main St",
# "LOWER - 62 Highland Rd", "12 Tivoli Dr Unit# basement", "Unit# 2 MAIN RIGHT SIDE".
# Without these the ad's description ("detached home ...") reads as a whole house.
SPLIT_TITLE_RE = re.compile(
    SPLIT_RE.pattern +
    r"|^\s*(basement|bsmt|lower|upper|main(\s+floor)?)\s*[-–—:]"
    r"|\bunit\s*#?\s*\d*\s*(basement|bsmt|lower|upper|main)\b"
    r"|\b(main|lower|upper)\s+(right|left)\s+side\b",
    re.I)

# Whole homes.
WHOLE_RE = re.compile(
    r"\b(entire|whole|full)\s+(house|home|unit|property|bungalow|duplex)\b"
    r"|\bsemi[- ]?detached\b|\bdetached\b|\btown\s?(house|home)\b|\bfreehold\b"
    r"|\bhouse\s+for\s+rent\b|\bhome\s+for\s+rent\b|\bentire\s+\d\s*(bed|bedroom)"
    r"|\b\d\s*(bed|bedroom|bdrm|br)\s+(house|home|bungalow)\b",
    re.I)

# Apartments and condos. Checked LAST of the four, so a basement unit or a room
# in a building is already spoken for. Two thirds of the Toronto feed is agent-
# syndicated condo ads that leave the unit type blank and describe themselves
# only by their unit number — "1801 - 628 Fleet Street" — so without these
# patterns 1,300 of 3,000 Toronto ads were unclassifiable.
APARTMENT_RE = re.compile(
    r"\bcondo(minium)?s?\b|\bapartment\b|\bpenthouse\b|\bloft\b|\bcorner\s+unit\b"
    r"|\b(bachelor|studio)\s+(suite|apartment|unit)\b"
    r"|\b(bed|bedroom|bath|bathroom|\d)\s+suite\b"
    r"|\bconcierge\b|\bhigh[- ]?floor\b|\bfloor[- ]to[- ]ceiling\b"
    r"|\bbuilding\s+amenit", re.I)
# The agent shorthand for a condo, in a title: a 3- or 4-digit unit number in
# front of a street address ("1801 - 628 Fleet Street"). Three digits minimum on
# purpose — townhouse complexes number their units 1-99 ("39 - 305 Garner Road"),
# and those are whole homes.
APARTMENT_TITLE_RE = re.compile(
    APARTMENT_RE.pattern + r"|^\s*(l?ph)?\d{3,4}[a-z]?\s*-\s*\d+\s"
    r"|\bunit\s*#?\s*(l?ph\s*\d{1,4}|\d{3,4})\b", re.I)

# Only consulted when nothing above matched — too weak to lead.
WEAK_SHARED_RE = re.compile(r"\bstudents?\s+welcome\b|\bstudent\s+rental\b", re.I)
WEAK_SPLIT_RE = re.compile(r"\bseparate\s+(entrance|side\s+entrance)\b|\bprivate\s+entrance\b", re.I)


def _infer_class(text: str, is_title: bool = False) -> str | None:
    if (SHARED_TITLE_RE if is_title else SHARED_RE).search(text):
        return "shared"
    if (SPLIT_TITLE_RE if is_title else SPLIT_RE).search(text):
        return "split"
    if WHOLE_RE.search(text):
        return "whole"
    if (APARTMENT_TITLE_RE if is_title else APARTMENT_RE).search(text):
        return "apartment"
    return None


def classify(row: dict) -> str:
    """Which of whole / apartment / split / shared / unknown this ad is.

    Kijiji's own `unittype` decides it when the poster filled it in (55 % do).
    Otherwise the title and then the description are read for keywords; the
    title outranks the description. Ads that stay `unknown` are reported
    separately and never counted in a statistic.
    """
    title = row.get("title") or ""
    description = row.get("description") or ""
    if SHARED_TITLE_RE.search(title) or SHARED_PRICING_RE.search(f"{title}\n{description}"):
        return "shared"

    unittype = (row.get("unittype") or "").strip().lower()
    if unittype and unittype != "not available":
        return UNITTYPE_CLASS.get(unittype, "unknown")

    for text, is_title in ((title, True), (description, False)):
        found = _infer_class(text, is_title)
        if found:
            return found

    both = f"{title}\n{description}"
    if WEAK_SHARED_RE.search(both):
        return "shared"
    if WEAK_SPLIT_RE.search(both):
        return "split"
    return "unknown"


def beds_of(row: dict) -> int | None:
    """Bedroom count as a whole number: '2.5' (2 + den) counts as 2, '0' is a bachelor."""
    value = _num(row.get("beds_raw"))
    return None if value is None else int(value)


def baths_label(raw) -> str:
    """Kijiji stores bathrooms in tenths: '10' is 1, '15' is 1.5, '20' is 2."""
    value = _num(raw)
    if value is None:
        return "?"
    value = value / 10
    return f"{value:g}"


def beds_label(raw) -> str:
    """How a bedroom count is written in the report."""
    value = _num(raw)
    if value is None:
        return "?"
    if value == 0:
        return "bachelor"
    whole = int(value)
    return f"{whole}+den" if value - whole >= 0.5 else str(whole)


# ------------------------------------------------------- money, dates, distance

def all_in(row: dict) -> float | None:
    """Asking rent plus a month of every utility the ad says is NOT included.

    Only an explicit "not included" adds anything. Most ads never mention
    internet at all, and treating silence as "you pay it" would quietly add $70
    to nearly every listing. The report footnotes how many ads said nothing.
    """
    if row.get("rent") is None:
        return None
    extra = sum(cost for key, cost in CONFIG["UTILITY_COST"].items()
                if row.get(key) == "0")
    return row["rent"] + extra


def utilities_known(row: dict) -> bool:
    return any(row.get(key) is not None for key in CONFIG["UTILITY_COST"])


def included_utilities(row: dict) -> str:
    """The short "what's in the rent" cell, e.g. 'heat, water'."""
    got = [key for key in CONFIG["UTILITY_COST"] if row.get(key) == "1"]
    if got:
        return ", ".join(got)
    return "none" if utilities_known(row) else "not said"


def age_days(row: dict, today=None) -> int | None:
    """How many days ago the ad first went up."""
    posted = row.get("posted")
    if not posted:
        return None
    try:
        day = datetime.date.fromisoformat(str(posted)[:10])
    except ValueError:
        return None
    return (_today(today) - day).days


def quantile(values: list[float], q: float) -> float | None:
    """The q-th quantile, interpolating between the two neighbouring values."""
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    pos = q * (len(xs) - 1)
    low = math.floor(pos)
    high = min(low + 1, len(xs) - 1)
    return xs[low] + (xs[high] - xs[low]) * (pos - low)


def median(values: list[float]) -> float | None:
    return quantile(values, 0.5)


def percentile_of(value: float, values: list[float]) -> int | None:
    """Where a rent sits: the share of comps asking strictly less, as a percent."""
    xs = [v for v in values if v is not None]
    if not xs or value is None:
        return None
    return round(100 * sum(1 for v in xs if v < value) / len(xs))


def hist_bins(asking: list[float], allin: list[float], width=None, top=None) -> list[dict]:
    """$200 bins spanning BOTH columns, so no all-in value falls off the top.

    `top` folds everything at or above that rent into one open-ended last bin —
    downtown Toronto has a handful of $9,000 penthouses that would otherwise add
    twenty empty rows. Every value still lands in exactly one bin.
    """
    width = width or CONFIG["BIN"]
    pool = [v for v in list(asking) + list(allin) if v is not None]
    if not pool:
        return []
    lo = math.floor(min(pool) / width) * width
    hi = math.ceil(max(pool) / width) * width
    if hi == lo:
        hi = lo + width
    if top is not None:
        top = min(math.ceil(top / width) * width, hi)
    edges = [lo + i * width for i in range(int((hi - lo) / width))]
    if top is not None:
        edges = [e for e in edges if e < top] + [top]

    def count(xs, left, right, last):
        return sum(1 for v in xs if v is not None
                   and (left <= v if right is None
                        else (left <= v < right or (last and v == right))))

    bins = []
    for i, left in enumerate(edges):
        open_ended = top is not None and i == len(edges) - 1
        right = None if open_ended else left + width
        last = (not open_ended) and i == len(edges) - 1
        bins.append({"lo": left, "hi": right,
                     "asking": count(asking, left, right, last),
                     "allin": count(allin, left, right, last)})
    return bins


# ------------------------------------------------------------ picking the comps

FROM_CONFIG = object()      # "use CONFIG['MAX_AGE_DAYS']", so None can mean "no limit"


def prepare(rows: list[dict], point: tuple[float, float] | None, today=None,
            max_age_days=FROM_CONFIG):
    """Add class, bedrooms, distance and all-in to every ad; drop the unusable.

    Returns (usable rows, a tally of what was dropped and why). The tally is
    printed every run: it is the cheapest way to notice a broken parser.

    `max_age_days=None` keeps stale ads: the website exports one file a day and
    filters by age in the browser, so the file must still hold the older ads.
    """
    max_age = CONFIG["MAX_AGE_DAYS"] if max_age_days is FROM_CONFIG else max_age_days
    import collections
    out, tally = [], collections.Counter()
    for row in rows:
        item = dict(row)
        item["klass"] = classify(row)
        item["beds"] = beds_of(row)
        item["all_in"] = all_in(row)
        item["age_days"] = age_days(row, today)
        item["dist_km"] = (
            haversine_km(point[0], point[1], row["lat"], row["lon"])
            if point and row.get("lat") is not None and row.get("lon") is not None
            else None)

        tally["parsed"] += 1
        if item["rent"] is None:
            tally["no asking rent"] += 1
        elif not (CONFIG["MIN_RENT"] <= item["rent"] <= CONFIG["MAX_RENT"]):
            tally["rent outside $%d–$%d" % (CONFIG["MIN_RENT"], CONFIG["MAX_RENT"])] += 1
        elif point is not None and item["dist_km"] is None:
            tally["no map point"] += 1
        elif item["beds"] is None:
            tally["no bedroom count"] += 1
        elif (max_age is not None and item["age_days"] is not None
                and item["age_days"] > max_age):
            tally["posted over %d days ago" % max_age] += 1
        else:
            out.append(item)

    out, dupes = drop_repostings(out)
    tally["usable"] += len(out)
    if dupes:
        tally["same unit posted twice"] += dupes
    return out, tally


def drop_repostings(rows: list[dict]):
    """Collapse the same unit advertised more than once; keep the newest ad.

    Agents relist: 62 Tivoli Drive appeared twice in one Hamilton feed under two
    ad ids, which would have made a 1-comp answer look like 2. Same map point,
    same rent, same bedroom count and same kind of unit is the test.
    """
    best: dict = {}
    order = []
    for row in rows:
        key = (round(row["lat"], 4) if row.get("lat") is not None else row.get("id"),
               round(row["lon"], 4) if row.get("lon") is not None else None,
               row.get("rent"), row.get("beds_raw"), row.get("klass"))
        if key not in best:
            best[key] = row
            order.append(key)
        elif (row.get("age_days") or 10 ** 6) < (best[key].get("age_days") or 10 ** 6):
            best[key] = row
    return [best[k] for k in order], len(rows) - len(best)


def beds_match(row: dict, beds: int, slack: int) -> bool:
    return row.get("beds") is not None and abs(row["beds"] - beds) <= slack


def nearby(rows, spec, radius=None, slack=None):
    """Everything that passes the filters a comp and an unclassified ad share:
    distance, bedrooms and (if asked) laundry in the unit."""
    radius = spec["radius_km"] if radius is None else radius
    slack = spec["beds_slack"] if slack is None else slack
    out = [r for r in rows
           if r.get("dist_km") is not None and r["dist_km"] <= radius
           and beds_match(r, spec["beds"], slack)
           and str(r.get("id")) != str(spec.get("exclude_id"))]
    if spec.get("in_unit_laundry"):
        out = [r for r in out if r.get("laundry_in_unit") == "1"]
    return out


def select_comps(rows: list[dict], spec: dict):
    """(the comps, the nearby ads whose kind of unit we could not work out).

    The unclassified list applies the same distance and bedroom filters, but not
    the unit-class one — so a real house behind a vague ad is visible rather than
    silently lost. Room shares are never in either list.
    """
    near = nearby(rows, spec)
    comps = [r for r in near if r["klass"] == spec["class"]]
    unknown = [r for r in near if r["klass"] == "unknown"]
    return (sorted(comps, key=lambda r: (r["all_in"] or 0)),
            sorted(unknown, key=lambda r: (r["all_in"] or 0)))


def sensitivity(rows: list[dict], spec: dict) -> list[dict]:
    """How the answer moves as the net widens: radius x exact/±1 bedrooms."""
    grid = []
    for radius in CONFIG["SENSITIVITY_RADII"]:
        row = {"radius": radius}
        for label, slack in (("exact", 0), ("pm1", 1)):
            picked = [r for r in nearby(rows, spec, radius=radius, slack=slack)
                      if r["klass"] == spec["class"]]
            row[label] = {"n": len(picked),
                          "median": median([r["rent"] for r in picked])}
        grid.append(row)
    return grid


def bounding_box(rows: list[dict]):
    """The corners of the area a downloaded feed actually covers.

    Trimmed to the 1st and 99th percentile rather than the outright extremes:
    one ad with a mistyped map point should not stretch a region a hundred
    kilometres and silence the edge warning for everyone else.
    """
    lats = [r["lat"] for r in rows if r.get("lat") is not None]
    lons = [r["lon"] for r in rows if r.get("lon") is not None]
    if not lats or not lons:
        return None
    return (quantile(lats, 0.01), quantile(lats, 0.99),
            quantile(lons, 0.01), quantile(lons, 0.99))


def boundary_hint(point, rows, radius_km, region) -> str | None:
    """Warn when the address sits near the edge of the feed we downloaded.

    Kijiji's regions are administrative, so comps a kilometre away can be filed
    under the next region and never appear. If the address is within the search
    radius of an edge of the ads we have, say which feed to add.
    """
    box = bounding_box(rows)
    sides = EDGE_NEIGHBOURS.get(region) or {}
    if box is None or not sides or point is None:
        return None
    min_lat, max_lat, min_lon, max_lon = box
    lat, lon = point
    per_deg_lat = 111.32
    per_deg_lon = 111.32 * math.cos(math.radians(lat))
    edges = {
        "south": abs(lat - min_lat) * per_deg_lat,
        "north": abs(max_lat - lat) * per_deg_lat,
        "west": abs(lon - min_lon) * per_deg_lon,
        "east": abs(max_lon - lon) * per_deg_lon,
    }
    close = sorted((d, name) for name, d in edges.items()
                   if d <= radius_km and sides.get(name))
    if not close:
        return None
    where = ", ".join(name for _, name in close)
    neighbours = sorted({n for _, name in close for n in sides[name]})
    return (f"This address is within {radius_km:g} km of the {where} edge of the "
            f"{REGIONS[region]['label']} feed, so some comps may be filed under a "
            f"neighbouring region. To include them: "
            f"`--regions {region},{','.join(neighbours)}`.")


# ---------------------------------------------------------------------- fetching

def page_url(region: str, page: int) -> str:
    """Page 1 has no /page-n/ segment; never add ?query= parameters — Kijiji 404s."""
    info = REGIONS[region]
    base = f"https://www.kijiji.ca/b-apartments-condos/{info['slug']}"
    tail = f"c37{info['id']}"
    return f"{base}/{tail}" if page == 1 else f"{base}/page-{page}/{tail}"


def fetch_page(url: str, session=None) -> dict | None:
    """Download one feed page and return its slimmed Apollo cache (None on failure)."""
    import requests
    session = session or requests.Session()
    try:
        resp = session.get(url, headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            print(f"    HTTP {resp.status_code}: {url}")
            return None
        return slim_state(extract_state(resp.text))
    except Exception as exc:                      # network hiccup, bad JSON, ...
        print(f"    error: {exc}")
        return None


DONE_MARKER = "done"          # deliberately not p*.json, which the readers glob


def feed_ready(region: str, date_str: str) -> bool:
    """Is that day's feed for that region already on disk?

    True when the sweep left its `done` marker, and also when the folder simply
    holds saved pages: days downloaded before the marker existed are complete,
    and fetch_region has always treated "there are pages here" as "this day is
    already downloaded".
    """
    day_dir = RAW_DIR / date_str / region
    if not day_dir.exists():
        return False
    return (day_dir / DONE_MARKER).exists() or bool(next(day_dir.glob("p*.json"), None))


def fetch_region(region: str, date_str: str, session=None, sleep=None, progress=None) -> int:
    """Walk a region's whole feed, saving each page. Returns pages written.

    `progress(region, page, total_pages)` is called after every page, so a
    caller watching from elsewhere (the website) can say how far along we are;
    total_pages is None until the first page reports the feed's size.

    Two traps, both seen live: a page can answer with no results and
    totalCount 0 part-way through a healthy sweep (retry once, then skip it),
    and the feed re-pages while we walk it (so the reader de-duplicates by id).
    """
    sleep = CONFIG["SLEEP"] if sleep is None else sleep
    out_dir = RAW_DIR / date_str / region
    existing = sorted(out_dir.glob("p*.json")) if out_dir.exists() else []
    if existing:
        print(f"  reusing {len(existing)} saved page(s) for {region} on {date_str}")
        return len(existing)
    out_dir.mkdir(parents=True, exist_ok=True)

    page, written, blanks = 1, 0, 0
    cap = CONFIG["MAX_PAGES"]
    seen_ids: set = set()
    total_count, capped = 0, False
    while page <= cap:
        state = fetch_page(page_url(region, page), session)
        rows, pag = ([], {}) if state is None else parse(state)

        if not rows:
            if blanks == 0:                       # the "0 results mid-run" trap
                blanks = 1
                time.sleep(2)
                state = fetch_page(page_url(region, page), session)
                rows, pag = ([], {}) if state is None else parse(state)
            if not rows:
                blanks += 1
                if blanks >= 3:
                    print(f"  stopping {region} at page {page}: two blank pages in a row")
                    break
                page += 1
                time.sleep(sleep)
                continue
        blanks = 0

        # Past Kijiji's browsing cap every page hands back the same ads again.
        # Saving them would double-count the last page and waste the sweep.
        fresh = {r["id"] for r in rows} - seen_ids
        if not fresh:
            capped = True
            print(f"  capped {region} at page {written} (Kijiji shows at most "
                  f"{written * 40:,} of {total_count:,} ads)")
            break
        seen_ids |= fresh

        (out_dir / f"p{page:04d}.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")
        written += 1

        total = pag.get("totalCount") or 0
        total_count = total or total_count
        offset, limit = pag.get("offset") or 0, pag.get("limit") or len(rows)
        if page == 1 and total:
            cap = min(math.ceil(total / max(limit, 1)) + CONFIG["PAGE_MARGIN"],
                      CONFIG["MAX_PAGES"])
        if page == 1 or page % 10 == 0:
            print(f"  {region} page {page}/{cap if total else '?'}"
                  f" ({offset + len(rows)} of {total} ads)")
        if progress is not None:
            progress(region, page, cap if total else None)
        if total and offset + limit >= total:
            break
        page += 1
        time.sleep(sleep)
    if not capped and total_count and len(seen_ids) < total_count \
            and written >= CONFIG["MAX_PAGES"]:
        capped = True
        print(f"  capped {region} at page {written} (Kijiji shows at most "
              f"{written * 40:,} of {total_count:,} ads)")
    (out_dir / DONE_MARKER).write_text(
        json.dumps({"pages": written, "capped": capped, "total_count": total_count}) + "\n",
        encoding="utf-8")
    print(f"  {region}: {written} page(s) saved to {out_dir}")
    return written


def read_marker(region: str, date_str: str) -> dict:
    """What the sweep recorded when it finished: pages, whether it hit the cap."""
    path = RAW_DIR / date_str / region / DONE_MARKER
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8").strip()
    try:
        found = json.loads(text)
    except ValueError:                       # the first marker was just a page count
        return {"pages": int(text)} if text.isdigit() else {}
    return found if isinstance(found, dict) else {}


def load_raw(region: str, date_str: str) -> list[dict]:
    """Read a saved day back as listing records, keeping the first copy of each id."""
    day_dir = RAW_DIR / date_str / region
    if not day_dir.exists():
        return []
    rows, seen = [], set()
    # Pages past the cap only repeat ads we already have, so a day downloaded
    # before the cap was known still reads exactly as a capped sweep would.
    for path in sorted(day_dir.glob("p*.json"))[:CONFIG["MAX_PAGES"]]:
        state = json.loads(path.read_text(encoding="utf-8"))
        for row in parse(state)[0]:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            row["region"] = region
            rows.append(row)
    return rows


# ------------------------------------------------- how much of the feed we see

def advertised_count(region: str, date_str: str) -> int | None:
    """How many ads the feed says it holds, read off its first saved page."""
    path = RAW_DIR / date_str / region / "p0001.json"
    if not path.exists():
        return None
    try:
        _, pagination = parse(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, CompsError):
        return None
    return pagination.get("totalCount")


def coverage(regions, date_str: str, rows: list[dict], today=None) -> list[dict]:
    """Per feed: ads advertised, ads we can actually reach, and how far back they go.

    Kijiji stops paging at 100 pages (4,000 ads). Toronto advertises 7,000+, so
    a third of its ads are simply unreachable — and the ones we can reach are the
    recently posted or bumped ones, which is a coverage limit the report has to
    admit rather than average over.
    """
    out = []
    for name in regions:
        mine = [r for r in rows if r.get("region") == name]
        advertised = advertised_count(name, date_str)
        marker = read_marker(name, date_str)
        pages = marker.get("pages") or len(
            list((RAW_DIR / date_str / name).glob("p*.json"))
            if (RAW_DIR / date_str / name).exists() else [])
        capped = marker.get("capped")
        if capped is None:                       # a day saved before we knew the cap
            capped = bool(advertised and len(mine) < advertised
                          and pages >= CONFIG["MAX_PAGES"])
        bumps = sorted((r.get("bumped") or r.get("posted") or "")[:10]
                       for r in mine if r.get("bumped") or r.get("posted"))
        oldest = bumps[0] if bumps else None
        days = None
        if oldest:
            try:
                days = (_today(today) - datetime.date.fromisoformat(oldest)).days
            except ValueError:
                days = None
        out.append({"region": name, "label": REGIONS.get(name, {}).get("label", name),
                    "advertised": advertised, "reachable": len(mine),
                    "capped": bool(capped), "oldest_bump": oldest, "days_back": days})
    return out


def coverage_note(cov) -> str | None:
    """The one sentence that admits what the feed would not show us."""
    hit = [c for c in (cov or []) if c["capped"] and c["advertised"]]
    if not hit:
        return None
    parts = []
    for c in hit:
        where = "this region" if len(cov) == 1 else f"the {c['label']} feed"
        if c["days_back"] is not None:
            days = c["days_back"]
            age = (f"the oldest one we can see was bumped {days} "
                   f"day{'s' if days != 1 else ''} ago")
        else:
            age = "they are the most recent ones"
        parts.append(
            f"Kijiji only lets us see the {c['reachable']:,} most recently posted or "
            f"bumped ads in {where} (it has {c['advertised']:,}); {age}, so older "
            f"listings that nobody bumped are not in these numbers.")
    return " ".join(parts)


def coverage_footer(cov) -> str | None:
    """The counts behind that sentence, for the footer of the report."""
    bits = [f"{c['label']} {c['reachable']:,} of {c['advertised']:,}"
            for c in (cov or []) if c["advertised"]]
    return ("Ads reachable in each feed: " + "; ".join(bits) + ".") if bits else None


# ------------------------------------------------------------------ the report

CLASS_WORDS = {
    "whole": "whole homes (house / townhouse / duplex)",
    "apartment": "apartments and condos",
    "split": "split units (basement / main-floor / upper)",
}
CLASS_WORD_ONE = {
    "whole": "whole home (house / townhouse / duplex)",
    "apartment": "apartment or condo",
    "split": "split unit (basement / main-floor / upper)",
}
COLUMNS = ["all-in", "asking", "beds", "baths", "ft²", "kind", "laundry", "park",
           "included", "km", "neighbourhood", "listed by", "posted", "ad"]


def _ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 11th, 67th."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }".replace(" ", "")


def _money(value) -> str:
    return "" if value is None else f"${value:,.0f}"


def _plain(value) -> str:
    """Kijiji writes an unanswered attribute as the words 'Not Available'."""
    return "?" if value in (None, "", "Not Available") else str(value)


def _laundry(row) -> str:
    if row.get("laundry_in_unit") == "1":
        return "in unit"
    if row.get("laundry_in_building") == "1":
        return "in building"
    if row.get("laundry_in_unit") == "0" or row.get("laundry_in_building") == "0":
        return "none"
    return "?"


def _cells(row: dict) -> list[str]:
    by = {"ownr": "landlord", "reprofessional": "agent"}.get(row.get("by") or "", "?")
    age = row.get("age_days")
    url = row.get("url") or ""
    return [
        _money(row.get("all_in")), _money(row.get("rent")), beds_label(row.get("beds_raw")),
        baths_label(row.get("baths_raw")),
        f"{row['sqft']:,.0f}" if row.get("sqft") else "",
        row.get("klass", ""), _laundry(row), _plain(row.get("parking")),
        included_utilities(row),
        f"{row['dist_km']:.1f}" if row.get("dist_km") is not None else "",
        (row.get("neighbourhood") or ""), by,
        "today" if age == 0 else (f"{age}d ago" if age is not None else "?"),
        f"[ad]({url})" if url else "",
    ]


def _table(rows: list[dict]) -> list[str]:
    out = ["| " + " | ".join(COLUMNS) + " |",
           "|" + "|".join(["---"] * len(COLUMNS)) + "|"]
    out += ["| " + " | ".join(_cells(r)) + " |" for r in rows]
    return out


def table_rows(rows: list[dict], cap=None) -> tuple[list[dict], str]:
    """At most `cap` rows to print — the closest ones — plus a note when trimmed.

    A 3 km circle in downtown Toronto holds hundreds of comps. Every statistic
    still uses all of them; only the printed table is trimmed, and the CSV beside
    the report keeps the lot.
    """
    cap = cap or CONFIG["TABLE_ROWS"]
    if len(rows) <= cap:
        return rows, ""
    closest = sorted(rows, key=lambda r: r.get("dist_km") or 0)[:cap]
    note = (f"Showing the {cap} closest of {len(rows)}, sorted by all-in cost. "
            f"All {len(rows)} are in the CSV beside this file, and every number "
            f"above counts all {len(rows)}.")
    return sorted(closest, key=lambda r: (r["all_in"] or 0)), note


def headline(picked: list[dict], spec: dict, hint: str | None = None,
             cov=None) -> list[str]:
    """The two or three sentences that answer the question on their own."""
    beds_word = "bachelor" if spec["beds"] == 0 else f"{spec['beds']}-bed"
    where = spec["label"]
    feeds = ", ".join(spec["regions"])
    n = len(picked)
    note = coverage_note(cov)
    kind = (CLASS_WORD_ONE if n == 1 else CLASS_WORDS).get(spec["class"], spec["class"])
    lead = (f"**n = {n}** comparable {beds_word} {kind} within {spec['radius_km']:g} km "
            f"of {where} (feed: {feeds}).")
    if n == 0:
        return [lead + " **No comps at all** — widen the radius or the bedroom count; "
                       "the sensitivity table below shows what that buys."] + \
               ([note] if note else [])

    asking = [r["rent"] for r in picked]
    allin = [r["all_in"] for r in picked]
    lines = [
        lead,
        f"Asking: median {_money(median(asking))}, middle half "
        f"{_money(quantile(asking, 0.25))}–{_money(quantile(asking, 0.75))}, "
        f"range {_money(min(asking))}–{_money(max(asking))}. "
        f"Est. all-in: median {_money(median(allin))}.",
    ]
    if spec.get("rent") is not None:
        pct = percentile_of(spec["rent"], asking)
        lines.append(f"Your {_money(spec['rent'])} sits at the **{_ordinal(pct)} percentile** "
                     f"of asking rent — {pct}% of these comps ask less.")
    if n < CONFIG["MIN_COMPS"]:
        lines.insert(1, f"**Only {n} comp{'s' if n != 1 else ''} — too few to trust a "
                        f"median. Read the sensitivity table below instead.**")
    if hint:
        lines.append(hint)
    if note:
        lines.append(note)
    return lines


def render_histogram(picked: list[dict]) -> list[str]:
    """A text bar chart, asking beside all-in, so the shape is visible."""
    if len(picked) < 3:
        return ["Too few comps to draw a shape."]
    asking = [r["rent"] for r in picked]
    allin = [r["all_in"] for r in picked]
    # Fold the thin top tail into one row rather than print twenty empty bands.
    pool = asking + allin
    top = quantile(pool, 0.97)
    if top is not None and max(pool) - top < 2 * CONFIG["BIN"]:
        top = None
    bins = hist_bins(asking, allin, top=top)
    biggest = max(max(b["asking"], b["allin"]) for b in bins) or 1
    per = max(1, math.ceil(biggest / CONFIG["MAX_BAR"]))
    width = math.ceil(biggest / per) + len(str(biggest)) + 3

    def bar(n):
        return ("█" * max(1, n // per) + f" {n}") if n else "·"

    out = ["```", f"{'rent band':>19}   {'asking':<{width}}{'all-in'}"]
    for b in bins:
        band = (f"${b['lo']:,.0f}+" if b["hi"] is None
                else f"${b['lo']:,.0f}–{b['hi'] - 1:,.0f}")
        out.append(f"{band:>19}   {bar(b['asking']):<{width}}{bar(b['allin'])}")
    out += ["```"]
    note = [f"Asking rent on the left, estimated all-in on the right "
            f"({len(picked)} comps in each column)."]
    if per > 1:
        note.insert(0, f"Each █ is {per} comps (a band with only one or two still "
                       f"shows one block).")
    return out + note


def render_sensitivity(grid: list[dict], spec: dict) -> list[str]:
    out = ["| radius | n (exactly " + ("bachelor" if spec["beds"] == 0 else f"{spec['beds']} bed")
           + ") | median asking | n (±1 bed) | median asking |",
           "|---|---|---|---|---|"]
    for row in grid:
        marker = " ←" if abs(row["radius"] - spec["radius_km"]) < 1e-9 else ""
        out.append(f"| {row['radius']:g} km{marker} | {row['exact']['n']} | "
                   f"{_money(row['exact']['median'])} | {row['pm1']['n']} | "
                   f"{_money(row['pm1']['median'])} |")
    return out


def render_md(date_str: str, picked: list[dict], unknown: list[dict], grid: list[dict],
              spec: dict, tally, hint: str | None = None, cov=None) -> str:
    beds_word = "bachelor" if spec["beds"] == 0 else f"{spec['beds']}-bed"
    out = [f"# Rental comps — {beds_word} {spec['class']} near {spec['label']} ({date_str})",
           "", "## 1. Headline", ""]
    out += headline(picked, spec, hint, cov)
    if spec.get("approximate"):
        out += ["", "*The exact house number was not found, so the map point is the "
                    "street, not the address — distances are approximate.*"]

    out += ["", "## 2. What the rents look like", ""] + render_histogram(picked)
    out += ["", "## 3. If we widen the net", "",
            "The honest check on the headline: how many comps, and what median, "
            "at each radius and bedroom tolerance.", ""]
    out += render_sensitivity(grid, spec)

    out += ["", f"## 4. The {len(picked)} comp{'s' if len(picked) != 1 else ''}", ""]
    if picked:
        shown, note = table_rows(picked)
        if note:
            out += [note, ""]
        out += _table(shown)
        sqfts = [(r["all_in"] / r["sqft"]) for r in picked if r.get("sqft")]
        if sqfts:
            out += ["", f"Median all-in cost per square foot: ${median(sqfts):.2f} "
                        f"(over the {len(sqfts)} comp{'s' if len(sqfts) != 1 else ''} "
                        f"that gave a size)."]
        blind = sum(1 for r in picked if not utilities_known(r))
        if blind:
            out += ["", f"{blind} of {len(picked)} said nothing about utilities, so their "
                        f"all-in estimate is just the asking rent."]
    else:
        out += ["None."]

    out += ["", f"## 5. Unclassified nearby ({len(unknown)})", "",
            "Same bedrooms, same radius, but the ad never says what kind of unit it is. "
            "These are in **no** statistic above — check them by hand.", ""]
    if unknown:
        shown, note = table_rows(unknown)
        if note:
            out += [note, ""]
        out += _table(shown)
    else:
        out += ["None."]

    out += ["", "---", "",
            "Where the ads came from: " +
            ", ".join(f"{k} {v}" for k, v in sorted(tally.items(), key=lambda kv: -kv[1])) + ".",
            ""]
    reach = coverage_footer(cov)
    if reach:
        out += [reach, ""]
    out += [
            "All-in = asking rent + " +
            " + ".join(f"${v} {k}" for k, v in CONFIG["UTILITY_COST"].items()) +
            " for whichever the ad marks as *not* included. An ad that says nothing "
            "about a utility is not charged for it.", ""]
    return "\n".join(out)


def write_csv(path: pathlib.Path, picked: list[dict], unknown: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["section"] + COLUMNS + ["id", "title", "url"])
        for section, rows in (("comp", picked), ("unclassified", unknown)):
            for row in rows:
                writer.writerow([section] + _cells(row) +
                                [row.get("id"), row.get("title"), row.get("url")])


# ------------------------------------------------- the website's daily data file

BY_WORDS = {"ownr": "landlord", "reprofessional": "agent"}
TITLE_EXPORT_CHARS = 80        # long enough for the hover text, short enough to ship


def export_ad(row: dict) -> dict:
    """One prepared ad as the short-keyed record the website reads.

    Short keys because the file is downloaded by every visitor: a day of Toronto
    is ~3,500 ads. Everything the page prints is computed HERE, in Python, so the
    browser never re-derives a number the command line already knows. No
    description text is ever written out.
    """
    beds_value = _num(row.get("beds_raw"))
    out = {
        "i": row.get("id"),
        "u": row.get("url") or "",
        "t": (row.get("title") or "")[:TITLE_EXPORT_CHARS],
        "r": row.get("rent"),
        "a": row.get("all_in"),
        "b": row.get("beds"),
        "ba": baths_label(row.get("baths_raw")),
        "k": row.get("klass"),
        "l": _laundry(row),
        "p": _plain(row.get("parking")),
        "inc": included_utilities(row),
        "la": row.get("lat"),
        "lo": row.get("lon"),
        "n": row.get("neighbourhood") or "",
        "by": BY_WORDS.get(row.get("by") or "", "?"),
        "d": row.get("age_days"),
    }
    if beds_value is not None and beds_value - int(beds_value) >= 0.5:
        out["bd"] = 1
    if row.get("sqft"):
        out["sf"] = row["sqft"]
    if not utilities_known(row):
        out["ur"] = 1
    return out


def export_region(region: str, date_str: str, today=None) -> dict | None:
    """That region's saved day as {file body, index entry}, or None if nothing saved."""
    rows = load_raw(region, date_str)
    if not rows:
        return None
    day = today or datetime.date.fromisoformat(date_str)

    # Three passes over the same day, each answering a different question:
    keep, _ = prepare(rows, None, day, max_age_days=None)   # what the page ships
    fresh, _ = prepare(rows, None, day)                     # what the feed covers
    _, tally = prepare(rows, (0.0, 0.0), day)               # the "where from" footer;
    # any map point gives the same tally — distance never drops an ad, it only
    # decides whether the ad HAS a point.

    ads = [export_ad(r) for r in keep if r["klass"] != "shared"]
    cov = coverage([region], date_str, rows, day)[0]
    entry = {
        "label": REGIONS.get(region, {}).get("label", region),
        "usable": len(ads),
        "reachable": cov["reachable"],
        "advertised": cov["advertised"],
        "capped": cov["capped"],
        "oldest_bump_days": cov["days_back"],
        # The website recomputes the edge-of-the-feed hint, so it needs the same
        # trimmed box the command line measures, over the same age-filtered ads.
        "box": list(bounding_box(fresh) or []),
        "tally": [[k, v] for k, v in tally.items()],
    }
    body = {"region": region, "label": entry["label"], "date": date_str, "ads": ads}
    return {"body": body, "entry": entry}


def do_export(date_str: str, out_dir: pathlib.Path, today=None) -> int:
    """Write site/data/<region>.json for every region saved on that day, plus index.json."""
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    index = {"date": date_str,
             "generated": datetime.datetime.now(datetime.UTC).replace(
                 microsecond=0).isoformat().replace("+00:00", "Z"),
             "regions": {}}
    for region in REGIONS:
        if region == "gta":
            continue
        found = export_region(region, date_str, today)
        if found is None:
            print(f"  {region}: no saved pages for {date_str}, skipped")
            continue
        (out_dir / f"{region}.json").write_text(
            json.dumps(found["body"], ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
        index["regions"][region] = found["entry"]
        print(f"  {region}: {len(found['body']['ads']):,} ads -> {out_dir / (region + '.json')}")
    if not index["regions"]:
        raise CompsError(f"nothing saved for {date_str}; run `uv run comps.py fetch` first")
    (out_dir / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  index -> {out_dir / 'index.json'}")
    return 0


# ---------------------------------------- the numbers the website has to reproduce

# `page: True` also records the local website's whole answer page, so the public
# one can be held to it word for word. Only the small answer carries it: a
# 268-comp table would put a quarter of a megabyte of HTML into git every time
# the saved day is refreshed, and both queries render through the same code.
EXPECTED_QUERIES = [
    {"name": "toronto-2bed-apartment", "region": "toronto",
     "point": [43.6534, -79.3839], "label": "100 Queen St W, Toronto, ON",
     "beds": 2, "class": "apartment", "rent": 2800, "page": False},
    {"name": "hamilton-3bed-whole", "region": "hamilton",
     "point": [43.2506661, -79.9335818], "label": "14 Butty Place, Hamilton, ON",
     "beds": 3, "class": "whole", "rent": 3000, "page": True},
    # Up by Waterdown, inside 3 km of the north edge of the Hamilton feed, so
    # this one carries the "some comps may be filed under Halton" hint — the
    # only thing the website works out from scratch instead of reading off the
    # export, and therefore the one that most needs checking.
    {"name": "hamilton-north-edge", "region": "hamilton",
     "point": [43.325, -79.90], "label": "Waterdown, ON",
     "beds": 3, "class": "whole", "rent": 2900, "page": True},
]


def expected_answer(query: dict, date_str: str, today=None) -> dict:
    """Every number the website must match, for one fixed query, from the CLI's own path."""
    day = today or datetime.date.fromisoformat(date_str)
    spec = {"beds": query["beds"], "class": query["class"],
            "radius_km": CONFIG["RADIUS_KM"], "beds_slack": CONFIG["BEDS_SLACK"],
            "in_unit_laundry": False, "rent": query["rent"], "label": query["label"],
            "address": None, "point": tuple(query["point"]), "offline": True,
            "exclude_id": None}
    found = answer(spec, [query["region"]], date_str, day)
    picked, asking = found["picked"], [r["rent"] for r in found["picked"]]
    allin = [r["all_in"] for r in picked]
    return {
        "query": {k: query[k] for k in
                  ("name", "region", "point", "label", "beds", "class", "rent")},
        "date": date_str,
        "n": len(picked),
        "median": median(asking), "q1": quantile(asking, 0.25), "q3": quantile(asking, 0.75),
        "min": min(asking) if asking else None, "max": max(asking) if asking else None,
        "all_in_median": median(allin),
        "percentile": percentile_of(query["rent"], asking),
        "grid": found["grid"],
        "unclassified": len(found["unknown"]),
        # Ties on all-in are broken by id, so a reshuffle of equal-cost ads on
        # either side of the port cannot fail the comparison.
        "comp_ids": [str(r["id"]) for r in
                     sorted(picked, key=lambda r: ((r["all_in"] or 0), str(r["id"])))],
        "headline": headline(picked, found["spec"], found["hint"], found["coverage"]),
        # The local website's own answer page, so the public one can be held to
        # it word for word rather than merely number for number.
        "html": local_results_html(found) if query.get("page") else None,
    }


def local_results_html(found: dict) -> str:
    """web.py's answer page, trimmed to the part the public page has to reproduce."""
    import web                      # only the fixture writer needs the local website
    page = web.render_results(found, "", "")
    body = page.split('<body><div class="page">\n', 1)[1]
    return body.split('<p class="links">', 1)[0]


def do_export_expected(date_str: str, out_dir: pathlib.Path, today=None) -> int:
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for query in EXPECTED_QUERIES:
        found = expected_answer(query, date_str, today)
        path = out_dir / f"{query['name']}.json"
        path.write_text(json.dumps(found, indent=1, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        print(f"  {query['name']}: n={found['n']} -> {path}")
    return 0


# --------------------------------------------------------------- a pasted ad

LIKE_RE = re.compile(r"kijiji\.ca/v-[a-z-]+/([a-z0-9-]+)/[^/]*/(\d+)", re.I)


def parse_like_url(url: str) -> tuple[str, str]:
    """A Kijiji ad link -> (region name, ad id). The city slug names the feed."""
    match = LIKE_RE.search(url)
    if not match:
        raise CompsError(f"that does not look like a Kijiji ad link: {url}")
    slug, ad_id = match.group(1).lower(), match.group(2)
    for name, info in REGIONS.items():
        if info["slug"] == slug:
            return name, ad_id
    raise CompsError(
        f"the link's city is {slug!r}, which is not one of the feeds this tool "
        f"downloads ({', '.join(k for k in REGIONS if k != 'gta')}). "
        f"Use --address instead.")


def find_ad(rows: list[dict], ad_id: str) -> dict:
    for row in rows:
        if str(row.get("id")) == str(ad_id):
            return row
    raise CompsError(
        f"ad {ad_id} is not in today's download of that region. Either it has just "
        f"been posted (re-run tomorrow), it has been taken down, or it is filed under "
        f"a different region. Use --address instead.")


# --------------------------------------------------------------------- the run

def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "query"


def load_regions(regions, date_str: str, offline: bool = False, progress=None) -> list[dict]:
    """Every ad in those feeds for that day, downloading any that are missing.

    `offline` (the CLI's --date) forbids downloading, so asking about a saved
    day never quietly fetches today's ads into that day's folder.
    """
    if not offline:
        import requests
        session = requests.Session()
        for name in regions:
            fetch_region(name, date_str, session, progress=progress)
    rows = []
    for name in regions:
        found = load_raw(name, date_str)
        if not found:
            raise CompsError(f"no saved pages for {name} on {date_str}. Run "
                             f"`uv run comps.py fetch --regions {name}` first.")
        rows += found
    return rows


def answer(spec: dict, regions, date_str: str, today=None, progress=None) -> dict:
    """The whole question, with no printing and no files written.

    Give it a spec (bedrooms, kind of unit, radius, and either a map `point` or
    an `address` to look up) and it returns everything the report is made of.
    """
    spec = dict(spec)
    regions = list(regions or [])
    point = spec.get("point")
    label = spec.get("label")

    if point is None:
        address = spec.get("address")
        if not address:
            raise CompsError("give me an address or a map point")
        cache = load_geocache()
        geo = geocode(address, cache=cache)
        save_geocache(cache)
        point = (geo["lat"], geo["lon"])
        label = label or address
        spec["approximate"] = geo.get("approximate", False)
        if not regions:
            regions = [route(geo)]
    if not regions:
        raise CompsError("no region to search; name one, e.g. --regions toronto")

    spec["point"] = point
    spec["label"] = label
    spec["regions"] = regions
    spec.setdefault("approximate", False)

    rows = load_regions(regions, date_str, spec.get("offline", False), progress)

    prepared, tally = prepare(rows, point, today)
    picked, unknown = select_comps(prepared, spec)
    grid = sensitivity(prepared, spec)
    hint = boundary_hint(point, prepared, spec["radius_km"], regions[0]) \
        if len(regions) == 1 else None
    cov = coverage(regions, date_str, rows, today)

    return {"spec": spec, "point": point, "label": label, "regions": regions,
            "date_str": date_str, "picked": picked, "unknown": unknown,
            "grid": grid, "hint": hint, "tally": tally, "coverage": cov}


def do_run(args, today=None) -> int:
    date_str = args.date or _today(today).isoformat()
    offline = args.date is not None
    names = [n.strip().lower() for n in (args.regions or "").split(",") if n.strip()]
    for name in names:
        if name not in REGIONS:
            raise CompsError(f"unknown region {name!r}; known: {', '.join(REGIONS)}")

    address, point, label, ad_id = None, None, None, None

    if args.address:
        address = args.address
        label = args.address
    elif args.near:
        try:
            lat, lon = (float(x) for x in args.near.split(","))
        except ValueError:
            raise CompsError("--near wants lat,lon, e.g. --near 43.6534,-79.3839")
        point, label = (lat, lon), f"{lat:.4f},{lon:.4f}"
        if not names:
            raise CompsError("--near has no address to route from, so it needs "
                             "--regions too, e.g. --regions toronto")
    elif args.like:
        region, ad_id = parse_like_url(args.like)
        names = names or [region]
        # The pasted ad supplies the specs, so its feed has to be read first.
        rows = load_regions(names, date_str, offline)
        ad = find_ad(rows, ad_id)
        point = (ad.get("lat"), ad.get("lon"))
        if point[0] is None:
            raise CompsError(f"ad {ad_id} has no map point, so there is nothing to "
                             f"measure distance from. Use --address instead.")
        label = ad.get("address") or ad.get("title") or args.like
        args.beds = args.beds if args.beds is not None else beds_of(ad)
        args.klass = args.klass or classify(ad)
        args.rent = args.rent if args.rent is not None else ad.get("rent")
        print(f"From the ad: {label} — {beds_label(ad.get('beds_raw'))} bed, "
              f"{args.klass}, {_money(ad.get('rent'))}")
        offline = True                 # the feeds are on disk now
    else:
        raise CompsError("give me --address, --near lat,lon, or --like <kijiji ad link>")

    if args.beds is None:
        raise CompsError("--beds is required")
    if args.klass not in CLASS_WORDS:
        raise CompsError(f"--class must be one of {', '.join(CLASS_WORDS)}")

    spec = {"beds": args.beds, "class": args.klass, "radius_km": args.radius_km,
            "beds_slack": args.beds_slack, "in_unit_laundry": args.in_unit_laundry,
            "rent": args.rent, "label": label, "address": address, "point": point,
            "offline": offline,
            # An ad pasted with --like must not be a comparable for itself.
            "exclude_id": ad_id}

    found = answer(spec, names, date_str, today)
    spec = found["spec"]
    picked, unknown, grid, tally, hint = (found["picked"], found["unknown"],
                                          found["grid"], found["tally"], found["hint"])
    label, cov = found["label"], found["coverage"]

    markdown = render_md(date_str, picked, unknown, grid, spec, tally, hint, cov)
    COMPS_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"{date_str}-{spec['beds']}{spec['class'][:3]}-{_slug(label)}"
    (COMPS_DIR / f"{stem}.md").write_text(markdown, encoding="utf-8")
    (COMPS_DIR / "latest.md").write_text(markdown, encoding="utf-8")
    write_csv(COMPS_DIR / f"{stem}.csv", picked, unknown)
    write_csv(COMPS_DIR / "latest.csv", picked, unknown)

    print()
    for line in headline(picked, spec, hint, cov):
        print(line.replace("**", ""))
    print(f"\n  {len(unknown)} unclassified nearby ad(s) listed separately.")
    print(f"  -> {COMPS_DIR / 'latest.md'}")
    return 0


def main(argv=None, today=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", default="run",
                        choices=["run", "fetch", "export", "export-expected"])
    parser.add_argument("--address", default=None, help="street address in the GTA or Hamilton")
    parser.add_argument("--near", default=None, help="lat,lon instead of an address")
    parser.add_argument("--like", default=None, help="a Kijiji ad link to copy the specs from")
    parser.add_argument("--beds", type=int, default=None, help="bedroom count (0 = bachelor)")
    parser.add_argument("--class", dest="klass", default=None,
                        choices=sorted(CLASS_WORDS), help="kind of unit")
    parser.add_argument("--rent", type=float, default=None, help="your asking rent")
    parser.add_argument("--radius-km", type=float, default=CONFIG["RADIUS_KM"])
    parser.add_argument("--beds-slack", type=int, default=CONFIG["BEDS_SLACK"])
    parser.add_argument("--in-unit-laundry", action="store_true")
    parser.add_argument("--regions", default=None, help="comma-separated feed names")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD of a saved download")
    parser.add_argument("--out", default=None,
                        help="where export writes (default site/data)")
    args = parser.parse_args(argv)

    if args.command == "export":
        date_str = args.date or _today(today).isoformat()
        return do_export(date_str, args.out or SITE_DATA_DIR)
    if args.command == "export-expected":
        date_str = args.date or _today(today).isoformat()
        return do_export_expected(date_str, args.out or (HERE / "tests" / "expected"))

    if args.command == "fetch":
        date_str = args.date or datetime.date.today().isoformat()
        names = [n.strip().lower() for n in (args.regions or "").split(",") if n.strip()]
        if not names:
            raise CompsError("fetch needs --regions, e.g. --regions hamilton")
        for name in names:
            if name not in REGIONS:
                raise CompsError(f"unknown region {name!r}; known: {', '.join(REGIONS)}")
        import requests
        session = requests.Session()
        for name in names:
            fetch_region(name, date_str, session)
        return 0
    return do_run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CompsError as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        sys.exit(2)
