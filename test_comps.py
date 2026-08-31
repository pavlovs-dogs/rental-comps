# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "pytest"]
# ///
"""Tests for comps.py. Nothing here touches the network.

tests/fixture_page.json is page 1 of the real Hamilton long-term-rental feed
captured 2026-08-30, slimmed by comps.slim_state() to its first 5 listings — the
same shape (and the same slimming) as every page saved under data/raw/.
"""

import datetime
import json
import pathlib
import re

import pytest

import comps

HERE = pathlib.Path(__file__).parent
TODAY = datetime.date(2026, 8, 30)


@pytest.fixture(scope="module")
def page():
    return json.loads((HERE / "tests" / "fixture_page.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- parse

def test_parse_reads_a_saved_page(page):
    rows, pagination = comps.parse(page)
    assert len(rows) == 5
    assert pagination["totalCount"] > 100          # a whole regional feed
    for row in rows:
        assert row["id"]
        assert "/v-apartments-condos/" in row["url"]
        assert isinstance(row["lat"], float) and isinstance(row["lon"], float)
        assert 42.5 < row["lat"] < 44.0            # Hamilton, not the null island
        assert -80.5 < row["lon"] < -79.0
        assert row["rent"] is None or 100 <= row["rent"] <= 20000


def test_parse_converts_price_from_cents():
    state = _state([_listing(id="1", amount=245000)])
    rows, _ = comps.parse(state)
    assert rows[0]["rent"] == 2450.0


def test_parse_survives_a_missing_price_and_missing_coordinates():
    state = _state([_listing(id="1", amount=None, coords=None)])
    rows, _ = comps.parse(state)
    assert rows[0]["rent"] is None
    assert rows[0]["lat"] is None and rows[0]["lon"] is None


def test_parse_reads_attributes_and_neighbourhood():
    state = _state([_listing(id="1", attrs={"numberbedrooms": "2.5",
                                            "numberbathrooms": "1",
                                            "unittype": "apartment",
                                            "heat": "1", "hydro": "0"},
                             hood="Corktown")])
    rows, _ = comps.parse(state)
    row = rows[0]
    assert row["beds_raw"] == "2.5"
    assert row["baths_raw"] == "1"
    assert row["unittype"] == "apartment"
    assert row["heat"] == "1" and row["hydro"] == "0"
    assert row["water"] is None
    assert row["neighbourhood"] == "Corktown"


def test_slim_state_keeps_shape_and_drops_everything_else(page):
    slimmer = comps.slim_state(page, limit=2)
    rows, _ = comps.parse(slimmer)
    assert len(rows) == 2
    assert rows == comps.parse(page)[0][:2]


def test_page_url_pattern():
    assert comps.page_url("hamilton", 1) == \
        "https://www.kijiji.ca/b-apartments-condos/hamilton/c37l80014"
    assert comps.page_url("hamilton", 3) == \
        "https://www.kijiji.ca/b-apartments-condos/hamilton/page-3/c37l80014"
    assert comps.page_url("toronto", 2) == \
        "https://www.kijiji.ca/b-apartments-condos/city-of-toronto/page-2/c37l1700273"


# ------------------------------------------------------ distance, money, spread

def test_distance_between_two_known_points():
    # CN Tower to Hamilton City Hall is about 58 km as the crow flies.
    km = comps.haversine_km(43.6426, -79.3871, 43.2560, -79.8711)
    assert 57 < km < 59
    assert comps.haversine_km(43.0, -79.0, 43.0, -79.0) == 0


def test_all_in_adds_only_the_utilities_the_ad_says_are_not_included():
    assert comps.all_in({"rent": 2000}) == 2000                      # nothing said
    assert comps.all_in({"rent": 2000, "hydro": "0"}) == 2110
    assert comps.all_in({"rent": 2000, "hydro": "1"}) == 2000        # included
    assert comps.all_in({"rent": 2000, "heat": "0", "hydro": "0",
                         "water": "0", "internet": "0"}) == 2310
    assert comps.all_in({"rent": None, "hydro": "0"}) is None


def test_utilities_known_and_the_included_cell():
    assert comps.utilities_known({"hydro": "0"}) is True
    assert comps.utilities_known({}) is False
    assert comps.included_utilities({"heat": "1", "water": "1", "hydro": "0"}) == "heat, water"
    assert comps.included_utilities({"heat": "0"}) == "none"
    assert comps.included_utilities({}) == "not said"


def test_median_and_quartiles():
    assert comps.median([1, 2, 3]) == 2
    assert comps.median([1, 2, 3, 4]) == 2.5
    assert comps.median([]) is None
    assert comps.quantile([1, 2, 3, 4, 5], 0.25) == 2
    assert comps.quantile([1, 2, 3, 4, 5], 0.75) == 4


def test_percentile_counts_only_comps_asking_strictly_less():
    xs = [1000, 2000, 2000, 3000]
    assert comps.percentile_of(2000, xs) == 25          # one of four is lower
    assert comps.percentile_of(999, xs) == 0
    assert comps.percentile_of(5000, xs) == 100
    assert comps.percentile_of(2000, []) is None


def test_age_in_days_and_staleness():
    assert comps.age_days({"posted": "2026-08-20T10:00:00.000Z"}, TODAY) == 10
    assert comps.age_days({"posted": None}, TODAY) is None


# ------------------------------------------------------------------- histogram

def test_histogram_bins_span_both_columns_and_every_comp_is_in_one():
    asking = [1500, 1750, 2000, 2400]
    allin = [1610, 1860, 2110, 2710]
    bins = comps.hist_bins(asking, allin, width=200)
    assert bins[0]["lo"] == 1400                        # floor of the minimum
    assert bins[-1]["hi"] == 2800                       # ceiling of the maximum
    assert sum(b["asking"] for b in bins) == len(asking)
    assert sum(b["allin"] for b in bins) == len(allin)


def test_a_value_exactly_on_the_top_edge_still_lands_in_a_bin():
    bins = comps.hist_bins([2000, 2400], [2400], width=200)
    assert sum(b["asking"] for b in bins) == 2
    assert sum(b["allin"] for b in bins) == 1


def test_the_thin_top_tail_folds_into_one_open_ended_band():
    asking = [2000, 2100, 2200, 2300, 9000]
    allin = [2000, 2100, 2200, 2300, 9000]
    bins = comps.hist_bins(asking, allin, width=200, top=2400)
    assert bins[-1]["hi"] is None and bins[-1]["lo"] == 2400
    assert bins[-1]["asking"] == 1
    assert sum(b["asking"] for b in bins) == 5      # nothing falls off the end
    assert sum(b["allin"] for b in bins) == 5


def test_histogram_of_nothing_is_empty():
    assert comps.hist_bins([], []) == []


# -------------------------------------------------------------- picking comps

def _ad(id="1", rent=2000, beds="2", klass_words="apartment", lat=43.25, lon=-79.87,
        posted="2026-08-20T00:00:00.000Z", **extra):
    row = {"id": id, "title": "A place", "description": "", "rent": rent,
           "beds_raw": beds, "unittype": klass_words, "lat": lat, "lon": lon,
           "posted": posted, "url": "u", "laundry_in_unit": None}
    row.update(extra)
    return row


POINT = (43.25, -79.87)
SPEC = {"beds": 2, "class": "apartment", "radius_km": 3.0, "beds_slack": 0,
        "in_unit_laundry": False, "rent": None}


def test_prepare_drops_the_unusable_and_says_why():
    rows = [_ad("ok"),
            _ad("norent", rent=None),
            _ad("cheap", rent=50),
            _ad("nocoords", lat=None, lon=None),
            _ad("nobeds", beds=None),
            _ad("stale", posted="2026-01-01T00:00:00.000Z")]
    kept, tally = comps.prepare(rows, POINT, TODAY)
    assert [r["id"] for r in kept] == ["ok"]
    assert tally["parsed"] == 6 and tally["usable"] == 1
    assert tally["no asking rent"] == 1
    assert tally["no map point"] == 1
    assert tally["no bedroom count"] == 1
    assert tally["posted over 45 days ago"] == 1


def test_the_same_unit_advertised_twice_is_counted_once():
    rows = [_ad("older", rent=2800, posted="2026-08-25T00:00:00.000Z"),
            _ad("newer", rent=2800, posted="2026-08-29T00:00:00.000Z"),
            _ad("other", rent=2900)]
    kept, tally = comps.prepare(rows, POINT, TODAY)
    assert sorted(r["id"] for r in kept) == ["newer", "other"]
    assert tally["same unit posted twice"] == 1
    assert tally["usable"] == 2


def test_select_comps_applies_class_bedrooms_and_distance():
    rows = [_ad("same"),
            _ad("house", klass_words="house"),
            _ad("3bed", beds="3"),
            _ad("far", lat=43.60),                         # ~39 km north
            _ad("den", beds="2.5")]                        # 2 + den counts as 2
    kept, _ = comps.prepare(rows, POINT, TODAY)
    picked, unknown = comps.select_comps(kept, SPEC)
    assert sorted(r["id"] for r in picked) == ["den", "same"]
    assert unknown == []


def test_a_pasted_ad_is_not_its_own_comparable():
    rows = [_ad("me"), _ad("other", rent=2400)]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    picked, _ = comps.select_comps(kept, dict(SPEC, exclude_id="me"))
    assert [r["id"] for r in picked] == ["other"]


def test_beds_slack_widens_the_bedroom_filter():
    rows = [_ad("2bed"), _ad("3bed", beds="3"), _ad("4bed", beds="4")]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    picked, _ = comps.select_comps(kept, dict(SPEC, beds_slack=1))
    assert sorted(r["id"] for r in picked) == ["2bed", "3bed"]


def test_in_unit_laundry_filter():
    rows = [_ad("has", laundry_in_unit="1"), _ad("hasnt", laundry_in_unit="0")]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    picked, _ = comps.select_comps(kept, dict(SPEC, in_unit_laundry=True))
    assert [r["id"] for r in picked] == ["has"]


def test_unclassified_ignores_the_class_filter_but_never_lets_a_room_share_in():
    rows = [_ad("mystery", klass_words="Not Available", title="Bright 2 bedroom"),
            _ad("room", klass_words="Not Available", title="Room for rent"),
            _ad("house", klass_words="house"),
            _ad("mystery_far", klass_words="Not Available", title="Bright 2 bedroom", lat=43.60),
            _ad("mystery_3bed", klass_words="Not Available", title="Bright home", beds="3")]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    picked, unknown = comps.select_comps(kept, SPEC)
    assert [r["id"] for r in unknown] == ["mystery"]       # bedrooms + radius still apply
    assert picked == []


def test_a_huge_comps_table_is_trimmed_to_the_closest_rows():
    rows = [_ad(str(i), rent=2000 + i, lat=43.25 + i / 1000) for i in range(60)]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    shown, note = comps.table_rows(kept, cap=40)
    assert len(shown) == 40
    assert "closest of 60" in note and "every number above counts all 60" in note
    assert max(r["dist_km"] for r in shown) < min(
        r["dist_km"] for r in kept if r not in shown)
    assert comps.table_rows(kept[:10], cap=40) == (kept[:10], "")


def test_sensitivity_grid_widens_the_net():
    rows = [_ad("near", rent=2000), _ad("mid", rent=2400, lat=43.27),
            _ad("wide", rent=3000, lat=43.285), _ad("3bed", beds="3", rent=2600)]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    grid = comps.sensitivity(kept, SPEC)
    assert [g["radius"] for g in grid] == [1.0, 2.0, 3.0, 5.0]
    assert grid[0]["exact"]["n"] == 1 and grid[0]["exact"]["median"] == 2000
    assert grid[-1]["exact"]["n"] == 3 and grid[-1]["exact"]["median"] == 2400
    assert grid[-1]["pm1"]["n"] == 4                       # the 3-bed joins in


# ------------------------------------------------------------- boundary hint

def test_boundary_hint_fires_near_the_edge_of_the_feed():
    feed = [_ad("a", lat=43.20, lon=-79.95), _ad("b", lat=43.30, lon=-79.75)]
    hint = comps.boundary_hint((43.30, -79.85), feed, 3.0, "hamilton")
    assert hint and "north" in hint and "--regions hamilton,halton" in hint


def test_boundary_hint_stays_quiet_on_a_side_with_only_water_beyond_it():
    # 100 Queen St W is a kilometre from the south edge of the Toronto feed, but
    # the other side of that edge is Lake Ontario.
    feed = [_ad("a", lat=43.60, lon=-79.60), _ad("b", lat=43.85, lon=-79.15)]
    assert comps.boundary_hint((43.61, -79.38), feed, 3.0, "toronto") is None
    north = comps.boundary_hint((43.84, -79.38), feed, 3.0, "toronto")
    assert north and "--regions toronto,york" in north


def test_boundary_hint_is_quiet_in_the_middle_of_a_region():
    feed = [_ad("a", lat=43.00, lon=-80.20), _ad("b", lat=43.50, lon=-79.50)]
    assert comps.boundary_hint((43.25, -79.85), feed, 3.0, "hamilton") is None


# ---------------------------------------------------------------- the report

REPORT_SPEC = dict(SPEC, label="14 Butty Place, Hamilton, ON", regions=["hamilton"],
                   rent=2500)


def _picked(n=6):
    rows = [_ad(str(i), rent=1800 + 200 * i, hydro="0") for i in range(n)]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    return kept


def test_headline_says_n_median_spread_and_percentile():
    lines = " ".join(comps.headline(_picked(), REPORT_SPEC))
    assert "n = 6" in lines
    assert "2-bed apartments and condos within 3 km of 14 Butty Place" in lines
    assert "median $2,300" in lines                 # 1800..2800 step 200
    assert "Est. all-in: median $2,410" in lines    # hydro not included: +110
    assert "67th percentile" in lines               # four of six ask under $2,500


def test_the_percentile_is_written_with_the_right_ordinal():
    assert comps._ordinal(1) == "1st"
    assert comps._ordinal(2) == "2nd"
    assert comps._ordinal(3) == "3rd"
    assert comps._ordinal(11) == "11th"
    assert comps._ordinal(67) == "67th"
    assert comps._ordinal(100) == "100th"


def test_headline_warns_when_there_are_too_few_comps():
    lines = " ".join(comps.headline(_picked(2), REPORT_SPEC))
    assert "too few to trust a median" in lines
    assert "sensitivity table" in lines


def test_headline_with_no_comps_at_all():
    lines = " ".join(comps.headline([], REPORT_SPEC))
    assert "n = 0" in lines and "No comps at all" in lines


def test_headline_carries_the_boundary_hint():
    lines = comps.headline(_picked(), REPORT_SPEC, hint="EDGE WARNING")
    assert lines[-1] == "EDGE WARNING"


def test_histogram_columns_each_account_for_every_comp():
    block = "\n".join(comps.render_histogram(_picked(8)))
    counts = [int(w) for w in re.findall(r"█ (\d+)", block)]
    assert sum(counts) == 16                        # 8 asking + 8 all-in


def test_histogram_is_skipped_when_there_is_nothing_to_see():
    assert comps.render_histogram(_picked(2)) == ["Too few comps to draw a shape."]


def test_report_has_all_five_parts():
    picked = _picked()
    grid = comps.sensitivity(picked, REPORT_SPEC)
    md = comps.render_md("2026-08-30", picked, [], grid, REPORT_SPEC,
                         {"parsed": 10, "usable": 6})
    for heading in ["## 1. Headline", "## 2. What the rents look like",
                    "## 3. If we widen the net", "## 4. The 6 comps",
                    "## 5. Unclassified nearby (0)"]:
        assert heading in md
    assert "| all-in | asking | beds |" in md
    assert "parsed 10" in md


def test_report_names_the_ads_that_said_nothing_about_utilities():
    rows = [_ad(str(i), rent=2000 + 100 * i) for i in range(5)]
    picked, _ = comps.prepare(rows, POINT, TODAY)
    md = comps.render_md("2026-08-30", picked, [], [], REPORT_SPEC, {})
    assert "5 of 5 said nothing about utilities" in md


def test_csv_carries_both_sections(tmp_path):
    picked = _picked(3)
    path = tmp_path / "out.csv"
    comps.write_csv(path, picked, picked[:1])
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert lines[0].startswith("section,all-in,asking,beds")
    assert sum(1 for l in lines if l.startswith("comp,")) == 3
    assert sum(1 for l in lines if l.startswith("unclassified,")) == 1


# ------------------------------------------------------------ a pasted ad link

def test_a_kijiji_link_names_its_region_and_ad_id():
    url = "https://www.kijiji.ca/v-apartments-condos/city-of-toronto/2-bed-condo/1741447533"
    assert comps.parse_like_url(url) == ("toronto", "1741447533")
    url2 = "https://www.kijiji.ca/v-apartments-condos/hamilton/basement-for-rent/1742787650"
    assert comps.parse_like_url(url2) == ("hamilton", "1742787650")


def test_a_link_from_a_region_we_do_not_download_says_so():
    url = "https://www.kijiji.ca/v-apartments-condos/ottawa/a-place/123"
    with pytest.raises(comps.CompsError) as err:
        comps.parse_like_url(url)
    assert "ottawa" in str(err.value)


def test_a_link_to_an_ad_we_did_not_download_says_what_to_do():
    with pytest.raises(comps.CompsError) as err:
        comps.find_ad([{"id": "1"}], "999")
    assert "not in today's download" in str(err.value)
    assert comps.find_ad([{"id": "1"}, {"id": "999"}], "999")["id"] == "999"


# ------------------------------------------------------------- geocode and route

def _hit(lat, lon, **parts):
    return [{"lat": str(lat), "lon": str(lon), "display_name": "somewhere",
             "address": parts}]


def _canned(replies):
    """A stand-in geocoder: a dict of exact query -> results, everything else a miss."""
    calls = []
    table = {k.lower(): v for k, v in replies.items()}

    def fetch(query):
        calls.append(query)
        return table.get(query.lower(), [])
    fetch.calls = calls
    return fetch


REGION_CASES = [
    ("100 Queen St W, Toronto, ON", {"city": "Toronto"}, "toronto"),
    ("300 City Centre Dr, Mississauga, ON", {"city": "Mississauga", "county": "Peel Region"}, "peel"),
    ("8000 Yonge St, Vaughan, ON", {"city": "Vaughan", "county": "York Region"}, "york"),
    ("2331 New St, Burlington, ON", {"city": "Burlington", "county": "Halton Region"}, "halton"),
    ("50 Centre St S, Oshawa, ON", {"city": "Oshawa", "county": "Durham Region"}, "durham"),
    ("14 Butty Place, Hamilton, ON", {"city": "Hamilton"}, "hamilton"),
]


@pytest.mark.parametrize("address,parts,region", REGION_CASES)
def test_geocode_then_route_picks_the_right_feed(address, parts, region):
    fetch = _canned({address: _hit(43.5, -79.5, **parts)})
    geo = comps.geocode(address, fetcher=fetch, sleep=0)
    assert comps.route(geo) == region
    assert geo["approximate"] is False
    assert (geo["lat"], geo["lon"]) == (43.5, -79.5)


def test_hamilton_wins_over_its_county():
    # Hamilton is a single-tier city; the reply may still carry a county-ish field.
    geo = {"address": {"city": "Hamilton", "county": "Golden Horseshoe"}}
    assert comps.route(geo) == "hamilton"


def test_an_amalgamated_town_is_retried_as_its_city():
    # Verified live: "201 Melville Street, Dundas, ON" finds nothing; Hamilton does.
    fetch = _canned({"201 Melville Street, Hamilton, ON": _hit(43.26, -79.95, city="Hamilton")})
    geo = comps.geocode("201 Melville Street, Dundas, ON", fetcher=fetch, sleep=0)
    assert comps.route(geo) == "hamilton"
    assert geo["query"] == "201 Melville Street, Hamilton, ON"
    assert geo["approximate"] is False
    assert fetch.calls[0] == "201 Melville Street, Dundas, ON"     # as typed, first


def test_dropping_the_house_number_is_flagged_approximate():
    fetch = _canned({"Butty Place, Hamilton, ON": _hit(43.2, -79.9, city="Hamilton")})
    geo = comps.geocode("14 Butty Place, Hamilton, ON", fetcher=fetch, sleep=0)
    assert geo["approximate"] is True
    assert geo["query"] == "Butty Place, Hamilton, ON"


def test_thornhill_is_swapped_for_vaughan():
    assert ("8000 Yonge St, Vaughan, ON", False) in \
        comps.address_variants("8000 Yonge St, Thornhill, ON")


def test_a_hopeless_address_says_what_it_tried():
    fetch = _canned({})
    with pytest.raises(comps.CompsError) as err:
        comps.geocode("999 Nowhere Rd, Atlantis, ON", fetcher=fetch, sleep=0)
    assert "999 Nowhere Rd, Atlantis, ON" in str(err.value)
    assert "--near" in str(err.value)


def test_an_address_outside_the_six_regions_asks_for_regions():
    geo = {"address": {"city": "Guelph", "county": "Wellington County"}}
    with pytest.raises(comps.CompsError) as err:
        comps.route(geo)
    assert "Guelph" in str(err.value) and "Wellington County" in str(err.value)
    assert "--regions" in str(err.value)


def test_the_cache_answers_the_second_time():
    fetch = _canned({"100 Queen St W, Toronto, ON": _hit(43.65, -79.38, city="Toronto")})
    cache = {}
    comps.geocode("100 Queen St W, Toronto, ON", fetcher=fetch, cache=cache, sleep=0)
    comps.geocode("100 Queen St W, Toronto, ON", fetcher=fetch, cache=cache, sleep=0)
    assert len(fetch.calls) == 1


# ------------------------------------------------------------------------ classify

def _row(unittype=None, title="", description="", beds=None):
    return {"unittype": unittype, "title": title, "description": description,
            "beds_raw": beds}


@pytest.mark.parametrize("unittype,expected", [
    ("house", "whole"),
    ("townhouse", "whole"),
    ("duplex-triplex", "whole"),
    ("apartment", "apartment"),
    ("condo", "apartment"),
    ("basement-apartment", "split"),
])
def test_classify_trusts_kijijis_own_unit_type(unittype, expected):
    assert comps.classify(_row(unittype=unittype, title="Nice place")) == expected


def test_classify_infers_whole_house_from_words():
    assert comps.classify(_row("Not Available", "Entire detached house for rent")) == "whole"
    assert comps.classify(_row(None, "Whole semi-detached home, 3 bed")) == "whole"


def test_classify_infers_split_from_subject_words():
    assert comps.classify(_row("Not Available", "2 bedroom basement apartment")) == "split"
    assert comps.classify(_row("Not Available", "Main floor unit for rent")) == "split"
    assert comps.classify(_row("Not Available", "Upper level unit available Sept 1")) == "split"
    assert comps.classify(_row("Not Available", "Basement for rent in quiet street")) == "split"


def test_classify_infers_a_condo_from_its_unit_number_or_its_words():
    # Real Toronto ads: the title is the unit number and the street address.
    assert comps.classify(_row("Not Available", "1801 - 628 FLEET STREET Toronto (Niagara)",
                               "Welcome to 628 Fleet Street, where luxury meets the skyline.")) == "apartment"
    assert comps.classify(_row("Not Available", "450 Dundas Street Unit# 1204 Hamilton")) == "apartment"
    assert comps.classify(_row("Not Available", "118 King Street East Unit# LPH13")) == "apartment"
    assert comps.classify(_row("Not Available", "2 bed near Yonge",
                               "2 Bedroom + Big Den & 2 Bath Condo at Yonge & Dundas.")) == "apartment"


def test_a_townhouse_unit_number_is_not_read_as_a_condo():
    # Townhouse complexes number units 1-99; condos number them by floor.
    town = "End unit townhome in a quiet enclave."
    assert comps.classify(_row("Not Available", "39 - 305 GARNER ROAD Hamilton", town)) == "whole"
    assert comps.classify(_row("Not Available", "201 Westbank Trail Unit# 45 Stoney Creek", town)) == "whole"
    # And a basement still beats a unit number.
    assert comps.classify(_row("Not Available", "BASEMENT - 1509 Main Street E",
                               "Detached home.")) == "split"


def test_classify_infers_shared_from_room_words():
    assert comps.classify(_row("Not Available", "Room for rent, shared kitchen")) == "shared"
    assert comps.classify(_row("Not Available", "Roommate wanted")) == "shared"


def test_a_whole_house_that_merely_mentions_a_basement_is_not_split():
    row = _row("Not Available", "Beautiful detached house for rent",
               "Finished basement with storage, basement laundry, plus basement fridge.")
    assert comps.classify(row) == "whole"


def test_a_shared_room_ad_beats_a_wrong_unit_type():
    row = _row("apartment", "Room for rent in shared apartment near Mac")
    assert comps.classify(row) == "shared"


def test_students_welcome_alone_does_not_make_an_ad_shared():
    assert comps.classify(_row("Not Available", "4 bedroom house, students welcome")) == "whole"
    assert comps.classify(_row("Not Available", "Students welcome, $700 per room")) == "shared"


def test_agent_shorthand_in_a_title_beats_a_house_word_in_the_description():
    # Real Hamilton ads: the title names the unit, the blurb describes the building.
    house = "Spacious detached home in a quiet family neighbourhood."
    assert comps.classify(_row("Not Available", "BASEMENT - 1509 Main Street E", house)) == "split"
    assert comps.classify(_row("Not Available", "LOWER - 62 Highland Road W", house)) == "split"
    assert comps.classify(_row("Not Available", "250 Highland Rd W Unit# 2 MAIN RIGHT SIDE", house)) == "split"
    assert comps.classify(_row("Not Available", "88 Lowinger Avenue Unit# basement", house)) == "split"
    # A street actually called Main is not a main-floor unit.
    assert comps.classify(_row("Not Available", "259 MAIN Street W, Grimsby", house)) == "whole"


def test_a_title_that_leads_with_one_bedroom_is_shared():
    assert comps.classify(_row("Not Available", "MASTER BEDROOM - 67 Burley Lane",
                               "Master bedroom with ensuite for rent in an end unit townhome.")) == "shared"
    # ... but the same words inside a whole-house description are just a room.
    assert comps.classify(_row("house", "3 bed home", "Large master bedroom upstairs.")) == "whole"


def test_a_silent_ad_stays_unknown():
    assert comps.classify(_row("Not Available", "Bright 2 bedroom near the park")) == "unknown"
    assert comps.classify(_row(None, "", "")) == "unknown"
    assert comps.classify(_row("Not Available", "", "")) == "unknown"


def test_the_title_outranks_the_description():
    row = _row("Not Available", "Basement apartment for rent",
               "The detached house sits on a large lot.")
    assert comps.classify(row) == "split"


def test_separate_entrance_only_splits_when_nothing_says_whole():
    assert comps.classify(_row("Not Available", "1 bed with separate entrance")) == "split"
    assert comps.classify(_row("Not Available", "Detached house, separate entrance to garage")) == "whole"


# ------------------------------------------------------------------------ bedrooms

def test_bedroom_count_uses_the_whole_number():
    assert comps.beds_of({"beds_raw": "2"}) == 2
    assert comps.beds_of({"beds_raw": "2.5"}) == 2          # 2 bedrooms + den
    assert comps.beds_of({"beds_raw": "0"}) == 0            # bachelor
    assert comps.beds_of({"beds_raw": None}) is None


def test_bathroom_count_is_stored_in_tenths():
    assert comps.baths_label("10") == "1"
    assert comps.baths_label("15") == "1.5"
    assert comps.baths_label("20") == "2"
    assert comps.baths_label(None) == "?"


def test_per_room_pricing_beats_the_ads_own_unit_type():
    # A real Hamilton ad: filed as "house", actually three rooms at $600 each.
    row = _row("house", "Off-campus student housing near McMaster University",
               "An all-female student house. 3 rooms are available from $600 to $690 per month.")
    assert comps.classify(row) == "shared"


def test_bedroom_label_names_dens_and_bachelors():
    assert comps.beds_label("2.5") == "2+den"
    assert comps.beds_label("3") == "3"
    assert comps.beds_label("0") == "bachelor"
    assert comps.beds_label(None) == "?"


# --------------------------------------------------------------- hand-made pages

# ------------------------------------------------- the page cap, and disclosing it

def _write_page(day_dir, page, listings, total=1000):
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / f"p{page:04d}.json").write_text(
        json.dumps(_state(listings, total=total)), encoding="utf-8")


def test_the_sweep_stops_when_a_page_only_repeats_ads_we_already_have(tmp_path, monkeypatch):
    """Kijiji caps browsing: past the cap every page returns the same ads again."""
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    first = _state([_listing(id=f"a{i}") for i in range(3)], total=500)
    second = _state([_listing(id=f"b{i}") for i in range(3)], total=500)
    served = []

    def fake_fetch_page(url, session=None):
        served.append(url)
        return first if len(served) == 1 else second      # page 3 repeats page 2

    monkeypatch.setattr(comps, "fetch_page", fake_fetch_page)
    written = comps.fetch_region("hamilton", "2026-08-30", sleep=0)

    assert written == 2                                    # the repeat is not saved
    saved = sorted(p.name for p in (tmp_path / "2026-08-30" / "hamilton").glob("p*.json"))
    assert saved == ["p0001.json", "p0002.json"]
    assert len(served) == 3
    marker = comps.read_marker("hamilton", "2026-08-30")
    assert marker["capped"] is True
    assert marker["pages"] == 2 and marker["total_count"] == 500


def test_a_sweep_that_reaches_the_end_of_the_feed_is_not_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    only = _state([_listing(id=f"a{i}") for i in range(3)], total=40)
    monkeypatch.setattr(comps, "fetch_page", lambda url, session=None: only)
    assert comps.fetch_region("hamilton", "2026-08-30", sleep=0) == 1
    marker = comps.read_marker("hamilton", "2026-08-30")
    assert marker["capped"] is False and marker["pages"] == 1


def test_the_sweep_never_walks_past_the_hard_page_ceiling(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    monkeypatch.setitem(comps.CONFIG, "MAX_PAGES", 3)
    served = []

    def fake_fetch_page(url, session=None):
        served.append(url)
        return _state([_listing(id=f"p{len(served)}-{i}") for i in range(3)], total=5000)

    monkeypatch.setattr(comps, "fetch_page", fake_fetch_page)
    assert comps.fetch_region("toronto", "2026-08-30", sleep=0) == 3
    assert len(served) == 3
    assert comps.read_marker("toronto", "2026-08-30")["capped"] is True


def test_reading_a_saved_day_counts_each_ad_once_and_stops_at_the_ceiling(tmp_path,
                                                                          monkeypatch):
    """A day downloaded before the cap was known still reads as a capped sweep."""
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    monkeypatch.setitem(comps.CONFIG, "MAX_PAGES", 2)
    day = tmp_path / "2026-08-30" / "toronto"
    _write_page(day, 1, [_listing(id="x1"), _listing(id="x2")])
    _write_page(day, 2, [_listing(id="x2"), _listing(id="x3")])   # x2 again
    _write_page(day, 3, [_listing(id="x9")])                      # past the ceiling
    rows = comps.load_raw("toronto", "2026-08-30")
    assert [r["id"] for r in rows] == ["x1", "x2", "x3"]


def test_coverage_says_how_much_of_the_feed_we_can_actually_see(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    monkeypatch.setitem(comps.CONFIG, "MAX_PAGES", 1)   # one page stands for a full sweep
    day = tmp_path / "2026-08-30" / "toronto"
    _write_page(day, 1, [_listing(id="x1")], total=7460)
    rows = [{"id": "x1", "region": "toronto", "bumped": "2026-08-17T09:00:00.000Z"},
            {"id": "x2", "region": "toronto", "bumped": "2026-08-29T09:00:00.000Z"}]
    cov = comps.coverage(["toronto"], "2026-08-30", rows, TODAY)
    assert len(cov) == 1
    assert cov[0]["advertised"] == 7460 and cov[0]["reachable"] == 2
    assert cov[0]["capped"] is True
    assert cov[0]["oldest_bump"] == "2026-08-17" and cov[0]["days_back"] == 13


def test_a_feed_we_can_see_all_of_is_not_reported_as_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    day = tmp_path / "2026-08-30" / "hamilton"
    _write_page(day, 1, [_listing(id="x1")], total=2)
    rows = [{"id": "x1", "region": "hamilton", "bumped": "2026-08-29T09:00:00.000Z"},
            {"id": "x2", "region": "hamilton", "bumped": "2026-08-30T09:00:00.000Z"}]
    cov = comps.coverage(["hamilton"], "2026-08-30", rows, TODAY)
    assert cov[0]["capped"] is False
    assert comps.coverage_note(cov) is None


CAPPED = [{"region": "toronto", "label": "City of Toronto", "advertised": 7460,
           "reachable": 3999, "capped": True, "oldest_bump": "2026-08-17",
           "days_back": 13}]
UNCAPPED = [{"region": "hamilton", "label": "Hamilton", "advertised": 1410,
             "reachable": 1410, "capped": False, "oldest_bump": "2026-04-17",
             "days_back": 135}]


def test_the_coverage_sentence_names_the_numbers_in_plain_words():
    note = comps.coverage_note(CAPPED)
    assert "3,999" in note and "7,460" in note
    assert "13 days ago" in note
    assert "bumped" in note and "not in these numbers" in note


def test_the_headline_carries_the_coverage_sentence_only_when_capped():
    rows = [_ad("a"), _ad("b")]
    kept, _ = comps.prepare(rows, POINT, TODAY)
    spec = dict(SPEC, label="here", regions=["toronto"])
    lines = comps.headline(kept, spec, None, CAPPED)
    assert any("only lets us see" in line for line in lines)
    assert all("only lets us see" not in line
               for line in comps.headline(kept, spec, None, UNCAPPED))
    assert all("only lets us see" not in line for line in comps.headline(kept, spec))


def test_the_report_discloses_the_cap_in_the_headline_and_the_footer():
    rows = [_ad("a"), _ad("b")]
    kept, tally = comps.prepare(rows, POINT, TODAY)
    spec = dict(SPEC, label="here", regions=["toronto"], approximate=False)
    report = comps.render_md("2026-08-30", kept, [], [], spec, tally, None, CAPPED)
    assert "only lets us see" in report
    assert "3,999 of 7,460" in report
    quiet = comps.render_md("2026-08-30", kept, [], [], spec, tally, None, UNCAPPED)
    assert "only lets us see" not in quiet
    assert "1,410 of 1,410" in quiet


def _listing(id="1", amount=200000, coords=(43.25, -79.87), attrs=None, hood=None,
             title="A place", description="", posted="2026-08-20T00:00:00.000Z"):
    location = {"address": "1 Main St", "neighbourhoodInfo": None,
                "coordinates": None if coords is None
                else {"latitude": coords[0], "longitude": coords[1]}}
    if hood:
        location["neighbourhoodInfo"] = {"__ref": f"Neighbourhood:{hood}"}
    return {
        "id": id, "title": title, "description": description,
        "price": None if amount is None else {"amount": amount, "__typename": "AmountPrice"},
        "location": location,
        "attributes": {"all": [{"canonicalName": k, "canonicalValues": [v]}
                               for k, v in (attrs or {}).items()]},
        "activationDate": posted, "sortingDate": posted,
        "url": f"/v-apartments-condos/hamilton/x/{id}",
    }


def _state(listings, total=1000):
    state = {"ROOT_QUERY": {"searchResultsPageByUrl({})": {
        "pagination": {"offset": 0, "limit": 40, "totalCount": total},
        "results": {"mainListings": [{"__ref": f"Listing:{x['id']}"} for x in listings]}}}}
    for item in listings:
        state[f"Listing:{item['id']}"] = item
        hood = (item["location"].get("neighbourhoodInfo") or {}).get("__ref")
        if hood:
            state[hood] = {"name": hood.split(":", 1)[1]}
    return state


# ------------------------------------------------ the website's daily data file

AD_KEYS = {"i", "u", "t", "r", "a", "b", "ba", "k", "l", "p", "inc", "la", "lo",
           "n", "by", "d"}
OPTIONAL_AD_KEYS = {"bd", "sf", "ur"}


def test_export_writes_only_the_keys_the_website_reads(tmp_path, monkeypatch, page):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    _write_page(tmp_path / "2026-08-30" / "hamilton", 1, [])
    (tmp_path / "2026-08-30" / "hamilton" / "p0001.json").write_text(
        json.dumps(page), encoding="utf-8")

    found = comps.export_region("hamilton", "2026-08-30", TODAY)
    ads = found["body"]["ads"]
    assert ads
    for ad in ads:
        assert AD_KEYS <= set(ad), f"missing {AD_KEYS - set(ad)}"
        assert set(ad) - AD_KEYS <= OPTIONAL_AD_KEYS, f"extra {set(ad) - AD_KEYS}"
    assert found["body"]["region"] == "hamilton"
    assert found["body"]["date"] == "2026-08-30"
    assert found["body"]["label"] == "Hamilton"


def test_export_never_ships_an_ads_description(tmp_path, monkeypatch, page):
    """The descriptions are megabytes of sales copy, and not ours to republish."""
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    day = tmp_path / "2026-08-30" / "hamilton"
    day.mkdir(parents=True)
    (day / "p0001.json").write_text(json.dumps(page), encoding="utf-8")

    rows = comps.load_raw("hamilton", "2026-08-30")
    blurbs = [r["description"] for r in rows if len(r.get("description") or "") > 40]
    assert blurbs, "the fixture should have at least one wordy ad"

    blob = json.dumps(comps.export_region("hamilton", "2026-08-30", TODAY)["body"])
    assert "description" not in blob
    for text in blurbs:
        assert text[:40] not in blob


def test_export_leaves_out_room_shares_and_keeps_everything_else(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    _write_page(tmp_path / "2026-08-30" / "hamilton", 1, [
        _listing(id="unit", title="2 bedroom apartment",
                 attrs={"numberbedrooms": "2", "unittype": "apartment"}),
        _listing(id="share", title="Room for rent in a shared house", coords=(43.26, -79.88),
                 attrs={"numberbedrooms": "2"}),
        _listing(id="old", title="2 bedroom apartment", coords=(43.27, -79.89),
                 attrs={"numberbedrooms": "2", "unittype": "apartment"},
                 posted="2026-01-01T00:00:00.000Z"),
    ])
    ads = comps.export_region("hamilton", "2026-08-30", TODAY)["body"]["ads"]
    ids = [a["i"] for a in ads]
    assert "share" not in ids                       # never a comp, never shown
    assert ids == ["unit", "old"]                   # stale ads ship; the page filters
    assert [a["d"] for a in ads] == [10, 241]


def test_export_counts_match_what_prepare_kept(tmp_path, monkeypatch, page):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    day = tmp_path / "2026-08-30" / "hamilton"
    day.mkdir(parents=True)
    (day / "p0001.json").write_text(json.dumps(page), encoding="utf-8")

    rows = comps.load_raw("hamilton", "2026-08-30")
    kept, _ = comps.prepare(rows, None, TODAY, max_age_days=None)
    wanted = [r for r in kept if r["klass"] != "shared"]

    found = comps.export_region("hamilton", "2026-08-30", TODAY)
    assert [a["i"] for a in found["body"]["ads"]] == [r["id"] for r in wanted]
    assert found["entry"]["usable"] == len(wanted)
    assert found["entry"]["reachable"] == len(rows)
    assert found["entry"]["advertised"] > 100
    assert len(found["entry"]["box"]) == 4
    assert dict(found["entry"]["tally"])["parsed"] == len(rows)


def test_export_writes_a_file_per_region_and_an_index(tmp_path, monkeypatch):
    monkeypatch.setattr(comps, "RAW_DIR", tmp_path)
    _write_page(tmp_path / "2026-08-30" / "hamilton", 1,
                [_listing(id="a", attrs={"numberbedrooms": "2", "unittype": "apartment"})])
    out = tmp_path / "site-data"
    comps.do_export("2026-08-30", out, TODAY)

    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["date"] == "2026-08-30"
    assert index["generated"].endswith("Z")
    assert list(index["regions"]) == ["hamilton"]      # the others saved nothing
    assert index["regions"]["hamilton"]["label"] == "Hamilton"
    assert index["regions"]["hamilton"]["usable"] == 1
    assert json.loads((out / "hamilton.json").read_text(encoding="utf-8"))["ads"]
    assert not (out / "toronto.json").exists()


def test_prepare_can_be_told_to_keep_stale_ads():
    rows = [_ad("fresh"),
            _ad("stale", rent=2500, posted="2026-01-01T00:00:00.000Z")]
    kept, tally = comps.prepare(rows, POINT, TODAY, max_age_days=None)
    assert sorted(r["id"] for r in kept) == ["fresh", "stale"]
    assert "posted over 45 days ago" not in tally


if __name__ == "__main__":
    # So `uv run test_comps.py` works: uv reads the dependency block at the top of
    # this file, then we hand control to pytest. Plain `uv run pytest` would run
    # without this script's dependencies.
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
