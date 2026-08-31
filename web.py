# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "pytest"]
# ///
"""A small website, on this Mac only, in front of comps.py.

Start it:

    uv run web.py

It opens http://127.0.0.1:8765 in the browser: type an address and the unit's
specs, press the button, and the page comes back with the comparable rentals
nearby — each with its asking rent, its estimated all-in cost, and a link to
the ad itself.

The first question of the day about a region has to download that region's
whole feed (about a minute for Hamilton, three for Toronto). That runs in the
background and the page shows how far along it is, refreshing itself until the
answer is ready. Nothing is published: the server listens on 127.0.0.1, which
only this computer can reach.
"""

from __future__ import annotations

import argparse
import datetime
import html
import http.server
import re
import threading
import urllib.parse
import webbrowser

import comps

HOST = "127.0.0.1"
PORT = 8765
REFRESH_SECONDS = 5
PAGE_OVERHEAD = 0.5        # seconds a page download costs on top of the polite pause

KINDS = [
    ("whole", "Whole home", "a house, townhouse or duplex you get all of"),
    ("apartment", "Apartment or condo", "a unit in an apartment building or condo"),
    ("split", "Split unit", "a basement, main-floor or upper unit carved out of a house"),
]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FormError(comps.CompsError):
    """Something typed into the form needs fixing."""


# ------------------------------------------------------------- the form's fields

def _one(params: dict, name: str) -> str:
    return (params.get(name) or [""])[0].strip()


def form_values(query: str) -> dict:
    """Exactly what was typed, kept as text so the form can be filled in again."""
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    return {name: _one(params, name) for name in
            ("address", "beds", "class", "rent", "radius_km", "beds_slack",
             "in_unit_laundry", "regions", "date")}


def parse_query(query: str) -> tuple[dict, list[str], str]:
    """A query string -> (spec, regions, date) — the same spec the CLI builds."""
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    address = _one(params, "address")
    if not address:
        raise FormError("Type an address first, e.g. 14 Butty Place, Hamilton, ON.")

    beds_text = _one(params, "beds")
    try:
        beds = int(beds_text)
    except ValueError:
        raise FormError(f"Bedrooms has to be a whole number from 0 to 5 "
                        f"(0 = bachelor); {beds_text!r} is not one.")
    if not 0 <= beds <= 5:
        raise FormError("Bedrooms has to be from 0 to 5 (0 = bachelor).")

    klass = _one(params, "class")
    if klass not in comps.CLASS_WORDS:
        raise FormError("Pick a kind of unit: whole home, apartment or split unit.")

    rent = _one(params, "rent")
    try:
        rent = float(rent.replace(",", "").lstrip("$")) if rent else None
    except ValueError:
        raise FormError(f"Your rent has to be a number; {rent!r} is not one.")

    radius = _one(params, "radius_km")
    try:
        radius_km = float(radius) if radius else comps.CONFIG["RADIUS_KM"]
    except ValueError:
        raise FormError(f"Radius has to be a number of kilometres; {radius!r} is not one.")
    if not 0 < radius_km <= 25:
        raise FormError("Radius has to be between 0 and 25 km.")

    slack = _one(params, "beds_slack")
    if slack not in ("", "0", "1"):
        raise FormError("Bedroom slack is either 0 (exact) or 1 (±1 bedroom).")
    beds_slack = int(slack) if slack else comps.CONFIG["BEDS_SLACK"]

    regions = [n.strip().lower() for n in _one(params, "regions").split(",") if n.strip()]
    for name in regions:
        if name not in comps.REGIONS:
            raise FormError(f"There is no feed called {name}; the ones this tool "
                            f"downloads are {', '.join(k for k in comps.REGIONS)}.")

    date_str = _one(params, "date")
    today = datetime.date.today().isoformat()
    if date_str:
        if not DATE_RE.match(date_str):
            raise FormError(f"The saved day has to be written YYYY-MM-DD; "
                            f"{date_str!r} is not.")
        try:
            datetime.date.fromisoformat(date_str)
        except ValueError:
            raise FormError(f"{date_str} is not a real date.")
    else:
        date_str = today

    spec = {
        "beds": beds, "class": klass, "radius_km": radius_km,
        "beds_slack": beds_slack,
        "in_unit_laundry": bool(_one(params, "in_unit_laundry")),
        "rent": rent, "label": address, "address": address, "point": None,
        # A saved day is answered from disk only — never download today's ads
        # into a folder labelled with an older date.
        "offline": date_str != today,
        "exclude_id": None,
    }
    return spec, regions, date_str


def resolve(spec: dict, regions: list[str]) -> tuple[dict, list[str]]:
    """Address -> map point and, unless the form named one, the feed to search.

    Done here rather than inside comps.answer() because we have to know which
    feeds are wanted before we can say whether they are downloaded yet. The
    lookup is cached on disk exactly as the command line caches it.
    """
    if spec.get("point") is None:
        cache = comps.load_geocache()
        geo = comps.geocode(spec["address"], cache=cache)
        comps.save_geocache(cache)
        spec = dict(spec, point=(geo["lat"], geo["lon"]),
                    approximate=geo.get("approximate", False))
        regions = regions or [comps.route(geo)]
    return spec, regions


# --------------------------------------------------------- background downloads

JOBS: dict[tuple[str, str], dict] = {}
JOBS_LOCK = threading.Lock()


def reset_jobs():
    """Forget every remembered download (used by the tests)."""
    with JOBS_LOCK:
        JOBS.clear()


def start_fetch(region: str, date_str: str, runner=None) -> dict:
    """Start that region's download, or join the one already running.

    One job per region and day, so ten browser refreshes do not start ten
    downloads. The job carries how far along it is and, if it broke, why.
    """
    key = (region, date_str)
    with JOBS_LOCK:
        job = JOBS.get(key)
        if job is not None:
            return job
        job = {"region": region, "date": date_str, "page": 0, "total": None,
               "error": None, "done": False, "thread": None}
        JOBS[key] = job

    def progress(_region, page, total):
        job["page"], job["total"] = page, total

    def work():
        import requests
        try:
            # One connection for the whole sweep, as the command line does —
            # not a fresh one for each of Toronto's 187 pages.
            (runner or comps.fetch_region)(region, date_str, requests.Session(),
                                           progress=progress)
        except Exception as exc:                  # network, disk, bad page, ...
            job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            job["done"] = True

    job["thread"] = threading.Thread(target=work, daemon=True,
                                     name=f"fetch-{region}-{date_str}")
    job["thread"].start()
    return job


def feed_available(region: str, date_str: str) -> bool:
    """Is that feed ready to be *read*? Not while we are still downloading it."""
    job = JOBS.get((region, date_str))
    if job is not None and not job["done"]:
        return False
    return comps.feed_ready(region, date_str)


# ------------------------------------------------------------------- the pages

STYLE = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { margin: 0; padding: 1.5rem 1rem 4rem;
       font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, sans-serif;
       color: #1c1c1e; background: #fbfbfa; }
.page { max-width: 1100px; margin: 0 auto; }
h1 { font-size: 1.5rem; margin: 0 0 .25rem; }
h2 { font-size: 1.1rem; margin: 2rem 0 .5rem; border-bottom: 1px solid #ddd;
     padding-bottom: .25rem; }
p { margin: .5rem 0; }
.sub { color: #666; margin-top: 0; }
.note { color: #666; font-size: .9rem; }
.msg { background: #fff3cd; border: 1px solid #e6cc80; border-radius: 6px;
       padding: .75rem 1rem; margin-bottom: 1rem; white-space: pre-line; }
form { background: #fff; border: 1px solid #e2e2e0; border-radius: 8px;
       padding: 1rem 1.25rem; max-width: 640px; }
fieldset { border: 0; padding: 0; margin: 0 0 1rem; }
legend, label.top { display: block; font-weight: 600; margin-bottom: .25rem; }
input[type=text], input[type=number] { width: 100%; padding: .45rem .6rem;
       border: 1px solid #c7c7c5; border-radius: 6px; font: inherit; background: #fff; }
.row { display: flex; gap: 1rem; flex-wrap: wrap; }
.row > div { flex: 1 1 150px; }
.kind label { display: block; margin: .15rem 0; font-weight: normal; }
.kind span { color: #666; }
.check { font-weight: normal; }
button { font: inherit; font-weight: 600; padding: .55rem 1.4rem; border-radius: 6px;
         border: 1px solid #1c6ea4; background: #1c6ea4; color: #fff; cursor: pointer; }
details { margin: 0 0 1rem; }
summary { cursor: pointer; color: #1c6ea4; }
.wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; margin: .5rem 0 1rem; }
table { border-collapse: collapse; font-size: .9rem; width: 100%; }
th, td { padding: .35rem .55rem; text-align: left; white-space: nowrap; }
td:first-child { max-width: 22rem; overflow: hidden; text-overflow: ellipsis; }
thead th { border-bottom: 2px solid #ccc; }
tbody tr:nth-child(odd) { background: #f2f2f0; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
a { color: #1c6ea4; }
.links { margin-top: 2rem; }
@media (prefers-color-scheme: dark) {
  body { color: #ececec; background: #16171a; }
  form, input[type=text], input[type=number] { background: #212227; color: #ececec;
        border-color: #3a3b40; }
  h2 { border-color: #3a3b40; }
  tbody tr:nth-child(odd) { background: #1e1f23; }
  .msg { background: #3a3320; border-color: #6b5c2e; }
  .sub, .note, .kind span { color: #a3a3a3; }
  a, summary { color: #79b8e8; }
}
"""

BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)
CODE_RE = re.compile(r"`(.+?)`", re.S)


def _rich(text: str) -> str:
    """Escape, then turn the report's **bold** and `code` into real HTML."""
    out = html.escape(text)
    out = BOLD_RE.sub(r"<strong>\1</strong>", out)
    return CODE_RE.sub(r"<code>\1</code>", out)


def _page(title: str, body: str, head: str = "") -> str:
    return (f"<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"{head}<title>{html.escape(title)}</title><style>{STYLE}</style></head>"
            f"<body><div class=\"page\">\n{body}\n</div></body></html>\n")


def render_form(values: dict, message: str | None = None) -> str:
    """The question page. `values` fills the fields back in after a mistake."""
    def val(name, default=""):
        return html.escape(str(values.get(name) or default))

    kinds = []
    for name, label, blurb in KINDS:
        checked = " checked" if values.get("class") == name else ""
        kinds.append(f'<label><input type="radio" name="class" value="{name}"{checked} '
                     f'required> {label} — <span>{blurb}</span></label>')

    slack = str(values.get("beds_slack") or "0")
    laundry = " checked" if values.get("in_unit_laundry") else ""
    msg = f'<div class="msg">{html.escape(message)}</div>' if message else ""

    body = f"""<h1>Rental comps</h1>
<p class="sub">What are comparable places asking near this address?</p>
{msg}
<form action="/q" method="get">
  <fieldset>
    <label class="top" for="address">Address</label>
    <input type="text" id="address" name="address" value="{val('address')}"
           placeholder="14 Butty Place, Hamilton, ON" autofocus>
  </fieldset>
  <div class="row">
    <div>
      <label class="top" for="beds">Bedrooms <span class="note">(0 = bachelor)</span></label>
      <input type="number" id="beds" name="beds" min="0" max="5" step="1"
             value="{val('beds')}" required>
    </div>
    <div>
      <label class="top" for="rent">Your rent <span class="note">(optional)</span></label>
      <input type="number" id="rent" name="rent" min="0" step="10" value="{val('rent')}"
             placeholder="2800">
    </div>
  </div>
  <fieldset class="kind">
    <legend>Kind of unit</legend>
    {"".join(kinds)}
  </fieldset>
  <details>
    <summary>More settings</summary>
    <div class="row">
      <div>
        <label class="top" for="radius_km">Radius (km)</label>
        <input type="number" id="radius_km" name="radius_km" min="0.5" max="25" step="0.5"
               value="{val('radius_km', comps.CONFIG['RADIUS_KM'])}">
      </div>
      <div>
        <label class="top" for="beds_slack">Bedroom slack</label>
        <select id="beds_slack" name="beds_slack">
          <option value="0"{' selected' if slack == '0' else ''}>0 — exactly this many</option>
          <option value="1"{' selected' if slack == '1' else ''}>1 — allow one more or fewer</option>
        </select>
      </div>
    </div>
    <p><label class="check"><input type="checkbox" name="in_unit_laundry"
       value="on"{laundry}> Only places with laundry in the unit</label></p>
    <label class="top" for="regions">Feeds to search <span class="note">(optional,
      e.g. toronto,peel)</span></label>
    <input type="text" id="regions" name="regions" value="{val('regions')}"
           placeholder="left blank, the address picks the feed">
    <p></p>
    <label class="top" for="date">Use a saved day <span class="note">(optional,
      YYYY-MM-DD; blank = today)</span></label>
    <input type="text" id="date" name="date" value="{val('date')}" placeholder="2026-08-30">
  </details>
  <button type="submit">Find the comps</button>
</form>
<p class="note">The first question of the day about a region downloads that region's whole
rental feed — about a minute for Hamilton, three for Toronto. The page tells you how far
along it is.</p>"""
    return _page("Rental comps", body)


def _minutes_left(page: int, total: int | None) -> str:
    if not total or total <= page:
        return ""
    seconds = (total - page) * (comps.CONFIG["SLEEP"] + PAGE_OVERHEAD)
    minutes = round(seconds / 60)
    if minutes < 1:
        return "less than a minute left"
    return f"about {minutes} minute{'s' if minutes != 1 else ''} left"


def render_progress(jobs: list[dict], query: str, values: dict) -> str:
    """The "still downloading" page: it reloads itself until the answer is ready."""
    lines = []
    for job in jobs:
        label = comps.REGIONS.get(job["region"], {}).get("label", job["region"])
        page, total = job["page"] or 0, job["total"]
        if not page:
            where = "starting…"
        elif total:
            left = _minutes_left(page, total)
            where = f"page {page} of {total}" + (f", {left}" if left else "")
        else:
            where = f"page {page}, still counting the pages…"
        lines.append(f"<p><strong>Downloading the {html.escape(label)} feed</strong> "
                     f"— {html.escape(where)}</p>")

    body = f"""<h1>Downloading the listings</h1>
<p class="sub">This happens once a day per region, because the whole feed is read a page at
a time with a polite pause between pages. Leave this page open — it refreshes itself and
shows the answer as soon as the download finishes.</p>
{"".join(lines)}
<p class="note">Asking about: {html.escape(values.get('address') or '')}</p>
<p class="links"><a href="/q?{html.escape(query)}">Refresh now</a> ·
<a href="/?{html.escape(query)}">Change the question</a></p>"""
    return _page("Downloading — rental comps", body,
                 head=f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">')


TABLE_COLUMNS = [
    ("ad", False), ("asking", True), ("est. all-in", True), ("beds", False),
    ("baths", False), ("ft²", True), ("kind", False), ("laundry", False),
    ("parking", False), ("included", False), ("km", True),
    ("neighbourhood", False), ("listed by", False), ("posted", False),
]
TITLE_CHARS = 48          # a headline long enough to recognise, short enough to scan


def _link(row: dict, text: str) -> str:
    """`text` as a link to the ad, with the ad's full title on hover."""
    url = row.get("url") or ""
    if not url:
        return text
    return (f'<a href="{html.escape(url, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer" '
            f'title="{html.escape(row.get("title") or "", quote=True)}">{text}</a>')


def _title_cell(row: dict) -> str:
    """The first column: the ad's own headline, linked, trimmed to fit."""
    title = (row.get("title") or "").strip() or "ad"
    if len(title) > TITLE_CHARS:
        title = title[:TITLE_CHARS - 1].rstrip() + "…"
    return _link(row, html.escape(title))


def _cells(row: dict) -> list[str]:
    """One listing as its table cells, everything escaped."""
    by = {"ownr": "landlord", "reprofessional": "agent"}.get(row.get("by") or "", "?")
    age = row.get("age_days")
    return [
        _title_cell(row),
        _link(row, html.escape(comps._money(row.get("rent")))),
        html.escape(comps._money(row.get("all_in"))),
        html.escape(comps.beds_label(row.get("beds_raw"))),
        html.escape(comps.baths_label(row.get("baths_raw"))),
        f"{row['sqft']:,.0f}" if row.get("sqft") else "",
        html.escape(row.get("klass") or ""),
        html.escape(comps._laundry(row)),
        html.escape(comps._plain(row.get("parking"))),
        html.escape(comps.included_utilities(row)),
        f"{row['dist_km']:.1f}" if row.get("dist_km") is not None else "",
        html.escape(row.get("neighbourhood") or ""),
        by,
        "today" if age == 0 else (f"{age}d ago" if age is not None else "?"),
    ]


def _table(rows: list[dict]) -> str:
    if not rows:
        return "<p>None.</p>"
    head = "".join(f'<th class="num">{html.escape(name)}</th>' if num
                   else f"<th>{html.escape(name)}</th>"
                   for name, num in TABLE_COLUMNS)
    body = []
    for row in rows:
        cells = "".join(f'<td class="num">{cell}</td>' if num else f"<td>{cell}</td>"
                        for cell, (_, num) in zip(_cells(row), TABLE_COLUMNS))
        body.append(f"<tr>{cells}</tr>")
    return (f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>')


def _grid_table(grid: list[dict], spec: dict) -> str:
    beds_word = "bachelor" if spec["beds"] == 0 else f"{spec['beds']} bed"
    head = (f'<tr><th>radius</th><th class="num">n (exactly {html.escape(beds_word)})</th>'
            f'<th class="num">median asking</th><th class="num">n (±1 bed)</th>'
            f'<th class="num">median asking</th></tr>')
    rows = []
    for row in grid:
        mark = " ←" if abs(row["radius"] - spec["radius_km"]) < 1e-9 else ""
        rows.append(
            f'<tr><td>{row["radius"]:g} km{mark}</td>'
            f'<td class="num">{row["exact"]["n"]}</td>'
            f'<td class="num">{html.escape(comps._money(row["exact"]["median"]))}</td>'
            f'<td class="num">{row["pm1"]["n"]}</td>'
            f'<td class="num">{html.escape(comps._money(row["pm1"]["median"]))}</td></tr>')
    return (f'<div class="wrap"><table><thead>{head}</thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def render_results(found: dict, query: str, values: dict) -> str:
    """The answer page: headline, every comp with a link, then the checks."""
    spec, picked, unknown = found["spec"], found["picked"], found["unknown"]
    beds_word = "bachelor" if spec["beds"] == 0 else f"{spec['beds']}-bed"
    title = (f"{beds_word} {spec['class']} near {spec['label']}")

    head_lines = "".join(
        f"<p>{_rich(line)}</p>"
        for line in comps.headline(picked, spec, found["hint"], found.get("coverage")))
    approximate = ("<p class=\"note\">The exact house number was not found, so the map point "
                   "is the street, not the address — distances are approximate.</p>"
                   if spec.get("approximate") else "")

    sqfts = [(r["all_in"] / r["sqft"]) for r in picked if r.get("sqft")]
    per_ft = (f"<p class=\"note\">Median all-in cost per square foot: "
              f"${comps.median(sqfts):.2f} (over the {len(sqfts)} comp"
              f"{'s' if len(sqfts) != 1 else ''} that gave a size).</p>") if sqfts else ""
    blind = sum(1 for r in picked if not comps.utilities_known(r))
    blind_note = (f"<p class=\"note\">{blind} of {len(picked)} said nothing about utilities, "
                  f"so their all-in estimate is just the asking rent.</p>") if blind else ""

    tally = ", ".join(f"{k} {v}" for k, v in
                      sorted(found["tally"].items(), key=lambda kv: -kv[1]))
    reach = comps.coverage_footer(found.get("coverage"))
    reach_note = f'<p class="note">{html.escape(reach)}</p>' if reach else ""
    all_in_note = ("All-in = asking rent + " +
                   " + ".join(f"${v} {k}" for k, v in comps.CONFIG["UTILITY_COST"].items()) +
                   " for whichever the ad marks as <em>not</em> included. An ad that says "
                   "nothing about a utility is not charged for it.")

    body = f"""<h1>{html.escape(title)}</h1>
<p class="sub">Feed: {html.escape(', '.join(found['regions']))} · {html.escape(found['date_str'])}</p>
{head_lines}{approximate}
<h2>The {len(picked)} comp{'s' if len(picked) != 1 else ''}</h2>
{_table(picked)}{per_ft}{blind_note}
<h2>If we widen the net</h2>
<p class="note">The honest check on the headline: how many comps, and what median, at each
radius and bedroom tolerance.</p>
{_grid_table(found["grid"], spec)}
<h2>Unclassified nearby ({len(unknown)})</h2>
<p class="note">Same bedrooms, same radius, but the ad never says what kind of unit it is.
These are in <strong>no</strong> statistic above — check them by hand.</p>
{_table(unknown)}
<hr>
<p class="note">Where the ads came from: {html.escape(tally)}.</p>
{reach_note}
<p class="note">{all_in_note}</p>
<p class="links"><a href="/?{html.escape(query)}">New search</a> ·
<a href="/q?{html.escape(query)}">Run this again</a></p>"""
    return _page(f"Comps — {title}", body)


# ---------------------------------------------------------------- the two routes

def handle(query: str, resolver=None) -> tuple[int, str]:
    """One /q request -> (status, HTML). No files are written."""
    values = form_values(query)
    try:
        spec, regions, date_str = parse_query(query)
        spec, regions = (resolver or resolve)(spec, regions)
    except comps.CompsError as exc:
        return 200, render_form(values, str(exc))
    except Exception as exc:              # the address lookup was unreachable, ...
        return 200, render_form(
            values, f"The address lookup did not answer ({type(exc).__name__}: {exc}). "
                    f"Check the internet connection and try again in a minute — "
                    f"OpenStreetMap allows one lookup a second.")

    missing = [r for r in regions if not feed_available(r, date_str)]
    if missing:
        if date_str != datetime.date.today().isoformat():
            names = ", ".join(missing)
            return 200, render_form(
                values, f"There is no saved download of {names} for {date_str}. "
                        f"Leave the saved-day box blank to download today's listings.")
        jobs = [start_fetch(name, date_str) for name in missing]
        broken = [j for j in jobs if j["error"]]
        if broken:
            return 200, render_form(
                values, "The download stopped: " +
                        "; ".join(f"{j['region']} — {j['error']}" for j in broken))
        if any(not j["done"] for j in jobs):
            return 200, render_progress(jobs, query, values)

    try:
        found = comps.answer(spec, regions, date_str)
    except comps.CompsError as exc:
        return 200, render_form(values, str(exc))
    except Exception as exc:              # an unreadable saved page, a bad row, ...
        return 200, render_form(
            values, f"Something went wrong working out the answer "
                    f"({type(exc).__name__}: {exc}).")
    return 200, render_results(found, query, values)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "rental-comps"

    def do_GET(self):                                     # noqa: N802 (stdlib name)
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/":
            status, page = 200, render_form(form_values(parts.query))
        elif parts.path == "/q":
            status, page = handle(parts.query)
        elif parts.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        else:
            status, page = 404, _page("Not found", "<h1>Not found</h1>"
                                      "<p><a href=\"/\">Start again</a></p>")
        blob = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def log_message(self, fmt, *args):
        print(f"  {self.address_string()} {fmt % args}")


def make_server(port: int = PORT) -> http.server.ThreadingHTTPServer:
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    return http.server.ThreadingHTTPServer((HOST, port), Handler)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-open", action="store_true",
                        help="do not open the browser")
    args = parser.parse_args(argv)

    server = make_server(args.port)
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"Rental comps is running at {url}")
    print("This computer only — nothing is published. Ctrl-C to stop.")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
