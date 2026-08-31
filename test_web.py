# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "pytest"]
# ///
"""Tests for web.py — the little local website in front of comps.py.

Nothing here touches the network: the download and the analysis are both
stubbed, so every test is about the website's own behaviour.
"""

import datetime
import re
import threading
import urllib.request

import pytest

import comps
import web

TODAY = datetime.date.today().isoformat()


@pytest.fixture(autouse=True)
def _clean_jobs():
    web.reset_jobs()
    yield
    web.reset_jobs()


# ------------------------------------------------------- the form -> a question

def test_a_query_becomes_a_spec_with_sensible_defaults():
    spec, regions, date_str = web.parse_query(
        "address=14+Butty+Place%2C+Hamilton%2C+ON&beds=3&class=whole")
    assert spec["address"] == "14 Butty Place, Hamilton, ON"
    assert spec["label"] == "14 Butty Place, Hamilton, ON"
    assert spec["beds"] == 3 and spec["class"] == "whole"
    assert spec["radius_km"] == comps.CONFIG["RADIUS_KM"]
    assert spec["beds_slack"] == comps.CONFIG["BEDS_SLACK"]
    assert spec["in_unit_laundry"] is False
    assert spec["rent"] is None
    assert spec["point"] is None and spec["offline"] is False
    assert regions == []
    assert date_str == TODAY


def test_the_optional_fields_are_read_when_given():
    spec, regions, _ = web.parse_query(
        "address=X&beds=0&class=apartment&rent=2800&radius_km=5&beds_slack=1"
        "&in_unit_laundry=on&regions=toronto%2C+peel")
    assert spec["beds"] == 0 and spec["rent"] == 2800.0
    assert spec["radius_km"] == 5.0 and spec["beds_slack"] == 1
    assert spec["in_unit_laundry"] is True
    assert regions == ["toronto", "peel"]


def test_a_bad_bedroom_count_is_refused_in_plain_words():
    with pytest.raises(comps.CompsError) as caught:
        web.parse_query("address=X&beds=seven&class=whole")
    assert "bedrooms" in str(caught.value).lower()

    with pytest.raises(comps.CompsError):
        web.parse_query("address=X&beds=9&class=whole")


def test_a_kind_of_unit_we_do_not_know_is_refused():
    with pytest.raises(comps.CompsError) as caught:
        web.parse_query("address=X&beds=2&class=castle")
    assert "kind of unit" in str(caught.value).lower()


def test_an_empty_address_is_refused():
    with pytest.raises(comps.CompsError) as caught:
        web.parse_query("address=+&beds=2&class=whole")
    assert "address" in str(caught.value).lower()


def test_an_unknown_region_is_refused():
    with pytest.raises(comps.CompsError) as caught:
        web.parse_query("address=X&beds=2&class=whole&regions=narnia")
    assert "narnia" in str(caught.value)


def test_a_saved_day_is_passed_through_and_a_blank_one_means_today():
    _, _, date_str = web.parse_query("address=X&beds=2&class=whole&date=2026-08-30")
    assert date_str == "2026-08-30"
    _, _, blank = web.parse_query("address=X&beds=2&class=whole&date=")
    assert blank == TODAY
    with pytest.raises(comps.CompsError):
        web.parse_query("address=X&beds=2&class=whole&date=yesterday")


# ------------------------------------------------------- is the feed downloaded?

def test_feed_ready_sees_a_day_that_is_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    assert comps.feed_ready("hamilton", "2026-08-30") is False

    day = tmp_path / "2026-08-30" / "hamilton"
    day.mkdir(parents=True)
    assert comps.feed_ready("hamilton", "2026-08-30") is False

    (day / "p0001.json").write_text("{}", encoding="utf-8")
    assert comps.feed_ready("hamilton", "2026-08-30") is True


def test_a_done_marker_alone_also_counts_as_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    day = tmp_path / "2026-08-30" / "toronto"
    day.mkdir(parents=True)
    (day / comps.DONE_MARKER).write_text("187\n", encoding="utf-8")
    assert comps.feed_ready("toronto", "2026-08-30") is True


# ----------------------------------------------------- the background download

def test_starting_the_same_download_twice_joins_one_job():
    started, go = [], threading.Event()

    def runner(region, date_str, session=None, sleep=None, progress=None):
        started.append(region)
        progress(region, 1, 187)
        go.wait(5)
        return 187

    first = web.start_fetch("toronto", TODAY, runner=runner)
    second = web.start_fetch("toronto", TODAY, runner=runner)
    assert first is second
    for _ in range(500):
        if first["page"]:
            break
        threading.Event().wait(0.01)
    assert first["page"] == 1 and first["total"] == 187
    go.set()
    first["thread"].join(5)
    assert started == ["toronto"]
    assert first["done"] is True and first["error"] is None


def test_a_download_that_fails_says_so():
    def runner(region, date_str, session=None, sleep=None, progress=None):
        raise RuntimeError("Kijiji said no")

    job = web.start_fetch("hamilton", TODAY, runner=runner)
    job["thread"].join(5)
    assert job["done"] is True
    assert "Kijiji said no" in job["error"]


def test_the_progress_page_counts_pages_and_reloads_itself():
    job = {"region": "toronto", "date": TODAY, "page": 40, "total": 187,
           "error": None, "done": False, "thread": None}
    html = web.render_progress([job], "address=X&beds=2&class=apartment", {})
    assert '<meta http-equiv="refresh" content="5">' in html
    assert "page 40 of 187" in html
    assert "Toronto" in html or "toronto" in html
    assert "minute" in html


def test_the_progress_page_copes_before_the_page_count_is_known():
    job = {"region": "hamilton", "date": TODAY, "page": 3, "total": None,
           "error": None, "done": False, "thread": None}
    html = web.render_progress([job], "address=X&beds=2&class=whole", {})
    assert "page 3" in html
    assert "10000" not in html


# ------------------------------------------------------------- the answer page

def _row(id, rent, all_in, url, title="A place", **extra):
    row = {"id": id, "title": title, "url": url, "rent": rent, "all_in": all_in,
           "beds_raw": "2", "baths_raw": "10", "sqft": 700, "klass": "apartment",
           "laundry_in_unit": "1", "parking": "1", "heat": "1", "hydro": "0",
           "water": None, "internet": None, "dist_km": 1.2,
           "neighbourhood": "Downtown", "by": "ownr", "age_days": 3}
    row.update(extra)
    return row


def _found(picked, unknown=(), hint=None):
    import collections
    spec = {"beds": 2, "class": "apartment", "radius_km": 3.0, "beds_slack": 0,
            "in_unit_laundry": False, "rent": 2800.0, "label": "100 Queen St W",
            "regions": ["toronto"], "approximate": False, "point": (43.65, -79.38),
            "address": "100 Queen St W", "offline": False, "exclude_id": None}
    grid = [{"radius": 1.0, "exact": {"n": 5, "median": 2500.0},
             "pm1": {"n": 9, "median": 2400.0}},
            {"radius": 3.0, "exact": {"n": 12, "median": 2650.0},
             "pm1": {"n": 30, "median": 2550.0}}]
    return {"spec": spec, "point": spec["point"], "label": spec["label"],
            "regions": ["toronto"], "date_str": TODAY, "picked": list(picked),
            "unknown": list(unknown), "grid": grid, "hint": hint,
            "tally": collections.Counter({"parsed": 100, "usable": 40})}


def _rows_of(page: str, table: int = 0) -> list[list[str]]:
    """Every row of the `table`-th table on the page, as its <td> cells."""
    block = page.split('<div class="wrap">')[1:][table]
    body = block.split("<tbody>")[1].split("</tbody>")[0]
    return [re.findall(r"<td[^>]*>(.*?)</td>", row)
            for row in body.split("<tr>")[1:]]


def _first_cells(page: str, table: int = 0) -> list[str]:
    return [row[0] for row in _rows_of(page, table)]


def _link_text(cell: str) -> str:
    """What the reader actually sees in a linked cell."""
    found = re.search(r"<a [^>]*>(.*?)</a>", cell, re.S)
    return found.group(1) if found else cell


def test_the_ad_link_is_the_first_column_and_reads_as_the_ads_own_title():
    rows = [_row("1", 2000, 2110, "https://www.kijiji.ca/v-a/1", title="Bright 2-bed"),
            _row("2", 2400, 2400, "https://www.kijiji.ca/v-a/2", title="Quiet corner unit"),
            _row("3", 3000, 3110, "https://www.kijiji.ca/v-a/3", title="Top floor, parking")]
    page = web.render_results(_found(rows), "address=X&beds=2&class=apartment", {})

    firsts = _first_cells(page)
    assert len(firsts) == 3
    for cell, row in zip(firsts, rows):
        assert f'href="{row["url"]}"' in cell           # the link leads the row
        assert _link_text(cell) == row["title"]         # and reads as the ad's title
        assert 'target="_blank"' in cell
        assert f'title="{row["title"]}"' in cell


def test_the_results_page_links_every_ad_with_its_price_in_all_in_order():
    rows = [_row("1", 2000, 2110, "https://www.kijiji.ca/v-a/1"),
            _row("2", 2400, 2400, "https://www.kijiji.ca/v-a/2"),
            _row("3", 3000, 3110, "https://www.kijiji.ca/v-a/3")]
    html = web.render_results(_found(rows), "address=X&beds=2&class=apartment", {})
    table = _rows_of(html)
    assert len(table) == 3
    for cells, row in zip(table, rows):                 # cheapest all-in first
        assert f'href="{row["url"]}"' in cells[0]       # the ad, leading the row
        assert f'href="{row["url"]}"' in cells[1]       # its price, linked too
        assert f"${row['rent']:,.0f}" in cells[1]
        assert f"${row['all_in']:,.0f}" in cells[2]
    assert 'target="_blank"' in html
    assert "n = 3" in html


def test_a_very_long_ad_title_is_trimmed_with_an_ellipsis():
    long = "Gorgeous fully renovated two bedroom suite with parking and locker"
    page = web.render_results(_found([_row("1", 2000, 2110, "https://x/1", title=long)]),
                              "address=X", {})
    shown = _link_text(_first_cells(page)[0])
    assert shown != long                                # trimmed to fit the column
    assert shown.endswith("…") and len(shown) <= web.TITLE_CHARS
    assert shown[:20] == long[:20]
    assert f'title="{long}"' in page                    # the whole thing on hover


def test_an_ad_with_no_title_still_leads_with_its_link():
    page = web.render_results(_found([_row("1", 2000, 2110, "https://x/1", title="")]),
                              "address=X", {})
    assert _link_text(_first_cells(page)[0]) == "ad"


def test_the_results_page_shows_the_sensitivity_grid_and_the_tally():
    html = web.render_results(_found([_row("1", 2000, 2110, "https://x/1")]),
                              "address=X", {})
    assert "3 km" in html and "$2,650" in html
    assert "Where the ads came from" in html and "parsed 100" in html


def test_the_results_page_lists_the_unclassified_ads_too():
    unknown = [_row("9", 1900, 1900, "https://www.kijiji.ca/v-a/9",
                    title="Nice spot", klass="unknown")]
    html = web.render_results(_found([], unknown), "address=X", {})
    assert "Unclassified nearby (1)" in html
    assert 'href="https://www.kijiji.ca/v-a/9"' in _first_cells(html, table=-1)[0]


CAPPED = [{"region": "toronto", "label": "City of Toronto", "advertised": 7460,
           "reachable": 3999, "capped": True, "oldest_bump": "2026-08-17",
           "days_back": 13}]
UNCAPPED = [{"region": "hamilton", "label": "Hamilton", "advertised": 1410,
             "reachable": 1410, "capped": False, "oldest_bump": "2026-04-17",
             "days_back": 135}]


def test_the_results_page_admits_what_the_feed_would_not_show():
    found = _found([_row("1", 2000, 2110, "https://x/1")])
    found["coverage"] = CAPPED
    page = web.render_results(found, "address=X", {})
    assert "only lets us see" in page
    assert "3,999" in page and "7,460" in page
    assert "13 days ago" in page
    assert "City of Toronto 3,999 of 7,460" in page


def test_the_results_page_stays_quiet_when_the_whole_feed_is_visible():
    found = _found([_row("1", 2000, 2110, "https://x/1")])
    found["coverage"] = UNCAPPED
    page = web.render_results(found, "address=X", {})
    assert "only lets us see" not in page
    assert "Hamilton 1,410 of 1,410" in page


def test_a_script_tag_in_a_title_cannot_escape_onto_the_page():
    nasty = _row("1", 2000, 2110, "https://www.kijiji.ca/v-a/1",
                 title="<script>alert('x')</script>",
                 neighbourhood="<script>alert('hood')</script>")
    html = web.render_results(_found([nasty]), "address=X", {})
    assert "<script>alert(" not in html
    assert "&lt;script&gt;" in html


def test_the_headline_bold_becomes_html_not_asterisks():
    html = web.render_results(_found([_row("1", 2000, 2110, "https://x/1")]),
                              "address=X", {})
    assert "**" not in html


# ------------------------------------------------------------- the error path

def test_a_bad_address_re_renders_the_form_with_what_was_typed():
    html = web.render_form({"address": "14 Nowhere Lane", "beds": "3",
                            "class": "whole"},
                           message="could not find that address")
    assert "could not find that address" in html
    assert 'value="14 Nowhere Lane"' in html
    assert 'value="3"' in html
    assert 'value="whole" checked' in html


def test_the_form_escapes_what_was_typed():
    html = web.render_form({"address": '"><script>alert(1)</script>'})
    assert "<script>alert(1)</script>" not in html


def test_an_address_lookup_that_will_not_answer_comes_back_as_the_form():
    """Nominatim rate-limits and the wifi drops; neither is a CompsError."""
    def resolver(spec, regions):
        raise ConnectionError("Nominatim said no")

    status, html = web.handle("address=100+Queen+St+W&beds=2&class=apartment",
                              resolver=resolver)
    assert status == 200
    assert 'action="/q"' in html
    assert "Nominatim said no" in html
    assert 'value="100 Queen St W"' in html


def test_a_broken_saved_page_comes_back_as_the_form_too(monkeypatch):
    monkeypatch.setattr(comps, "feed_ready", lambda region, date_str: True)

    def boom(*a, **k):
        raise ValueError("Expecting value: line 1 column 1")

    monkeypatch.setattr(comps, "answer", boom)
    status, html = web.handle("address=X&beds=2&class=whole",
                              resolver=lambda spec, regions: (spec, ["hamilton"]))
    assert status == 200
    assert 'action="/q"' in html
    assert "Expecting value" in html


def test_the_blank_form_offers_the_three_kinds_of_unit():
    html = web.render_form({})
    for kind in ("whole", "apartment", "split"):
        assert f'value="{kind}"' in html
    assert "0 = bachelor" in html
    assert 'action="/q"' in html


# ------------------------------------------------------------------ end to end

def test_the_server_serves_the_form_and_an_answer(monkeypatch):
    monkeypatch.setattr(comps, "feed_ready", lambda region, date_str: True)
    monkeypatch.setattr(
        comps, "answer",
        lambda spec, regions, date_str, today=None, progress=None:
            _found([_row("1", 2000, 2110, "https://www.kijiji.ca/v-a/1")]))
    monkeypatch.setattr(
        web, "resolve",
        lambda spec, regions: (dict(spec, point=(43.65, -79.38)),
                               regions or ["toronto"]))

    server = web.make_server(0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/", timeout=10) as resp:
            assert resp.status == 200
            assert 'action="/q"' in resp.read().decode("utf-8")
        url = base + "/q?address=100+Queen+St+W&beds=2&class=apartment&rent=2800"
        with urllib.request.urlopen(url, timeout=10) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
        assert 'href="https://www.kijiji.ca/v-a/1"' in _first_cells(body)[0]
        assert "$2,000" in body
    finally:
        server.shutdown()
        server.server_close()


def test_a_missing_saved_day_never_starts_a_download(monkeypatch):
    """Asking about an old day we never downloaded must not fetch today's ads
    into that day's folder."""
    monkeypatch.setattr(comps, "feed_ready", lambda region, date_str: False)

    def boom(*a, **k):
        raise AssertionError("started a download for a past day")

    monkeypatch.setattr(web, "start_fetch", boom)
    status, html = web.handle("address=X&beds=2&class=whole&date=2020-01-01",
                              resolver=lambda spec, regions: (spec, ["hamilton"]))
    assert status == 200
    assert "2020-01-01" in html and 'action="/q"' in html


def test_a_missing_feed_for_today_starts_the_download_and_shows_progress(monkeypatch):
    monkeypatch.setattr(comps, "feed_ready", lambda region, date_str: False)
    job = {"region": "toronto", "date": TODAY, "page": 2, "total": 187,
           "error": None, "done": False, "thread": None}
    monkeypatch.setattr(web, "start_fetch", lambda region, date_str: job)
    status, html = web.handle("address=X&beds=2&class=apartment",
                              resolver=lambda spec, regions: (spec, ["toronto"]))
    assert status == 200
    assert "page 2 of 187" in html
    assert 'http-equiv="refresh"' in html


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
