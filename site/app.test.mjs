// Does the website give the same answer as the command-line tool?
//
//     node --test site/app.test.mjs
//
// tests/expected/*.json holds what `uv run comps.py` worked out for two fixed
// questions about the day saved in data/raw/, written by
// `uv run comps.py export-expected --date 2026-08-30`. This file asks app.js the
// same two questions, off site/data/*.json, and insists on the same numbers.
// Regenerate both together (export, then export-expected) when the saved day
// changes; a disagreement here means a visitor would read a different number
// than the tool prints, which is the one thing this project must never do.

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as app from "./app.js";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, "..");
const read = (p) => JSON.parse(fs.readFileSync(p, "utf8"));

const EXPECTED_DIR = path.join(ROOT, "tests", "expected");
const DATA_DIR = path.join(HERE, "data");

const haveData = fs.existsSync(path.join(DATA_DIR, "index.json"));
if (!haveData) {
  throw new Error("site/data is missing — run `uv run comps.py export --date 2026-08-30` "
    + "(after `uv run comps.py fetch`) before this test.");
}

const index = read(path.join(DATA_DIR, "index.json"));
const expected = fs.readdirSync(EXPECTED_DIR).filter((n) => n.endsWith(".json"))
  .map((name) => read(path.join(EXPECTED_DIR, name)));

/** The comps, tie-broken by id, so equal-cost ads cannot reorder the comparison. */
function idsInOrder(picked) {
  return picked.map((r, i) => [r, i])
    .sort((a, b) => ((a[0].a || 0) - (b[0].a || 0))
      || (String(a[0].i) < String(b[0].i) ? -1 : 1))
    .map(([r]) => String(r.i));
}

function ask(want) {
  const region = want.query.region;
  const file = read(path.join(DATA_DIR, `${region}.json`));
  const meta = index.regions[region];
  const spec = {
    beds: want.query.beds,
    class: want.query.class,
    radius_km: app.CONFIG.RADIUS_KM,
    beds_slack: app.CONFIG.BEDS_SLACK,
    in_unit_laundry: false,
    rent: want.query.rent,
    label: want.query.label,
    point: want.query.point,
    regions: [region],
  };
  return { found: app.answer(file.ads, spec, meta), spec, meta, date: file.date };
}

for (const want of expected) {
  test(`${want.query.name}: the website counts the same comps`, () => {
    const { found, date } = ask(want);
    assert.equal(date, want.date, "the exported day is not the day the fixture measured");
    assert.equal(found.picked.length, want.n);
    assert.equal(found.unknown.length, want.unclassified);
    assert.deepEqual(idsInOrder(found.picked), want.comp_ids);
  });

  test(`${want.query.name}: the website reports the same statistics`, () => {
    const { found, spec } = ask(want);
    const asking = found.picked.map((r) => r.r);
    const allin = found.picked.map((r) => r.a);
    assert.equal(app.median(asking), want.median);
    assert.equal(app.quantile(asking, 0.25), want.q1);
    assert.equal(app.quantile(asking, 0.75), want.q3);
    assert.equal(asking.length ? Math.min(...asking) : null, want.min);
    assert.equal(asking.length ? Math.max(...asking) : null, want.max);
    assert.equal(app.median(allin), want.all_in_median);
    assert.equal(app.percentileOf(spec.rent, asking), want.percentile);
  });

  test(`${want.query.name}: the widen-the-net table matches`, () => {
    const { found } = ask(want);
    assert.equal(found.grid.length, want.grid.length);
    found.grid.forEach((row, i) => {
      const wanted = want.grid[i];
      assert.equal(row.radius, wanted.radius);
      for (const key of ["exact", "pm1"]) {
        assert.equal(row[key].n, wanted[key].n, `${wanted.radius} km ${key} count`);
        assert.equal(row[key].median, wanted[key].median, `${wanted.radius} km ${key} median`);
      }
    });
  });

  test(`${want.query.name}: the headline reads the same`, () => {
    const { found, spec, meta } = ask(want);
    assert.deepEqual(app.headline(found.picked, spec, found.hint, meta), want.headline);
  });

  test(`${want.query.name}: the whole answer page reads the same`, (t) => {
    if (!want.html) {
      t.skip("only the small answer carries a page fixture — see EXPECTED_QUERIES");
      return;
    }
    const { found, meta, date } = ask(want);
    const mine = app.renderResults(found, meta, date).split('<p class="links">')[0];
    assert.equal(mine, want.html);
  });
}

// ------------------------------------------------- the arithmetic Python does

test("a half rounds to the even neighbour, as Python rounds it", () => {
  assert.equal(app.money(2500.5), "$2,500");          // JavaScript alone would say 2,501
  assert.equal(app.money(2501.5), "$2,502");
  assert.equal(app.money(2500.4), "$2,500");
  assert.equal(app.money(2500.6), "$2,501");
  assert.equal(app.money(null), "");
  assert.equal(app.percentileOf(2, [1, 2, 3, 4, 5, 6, 7, 8]), 12);   // 12.5, not 13
});

test("quantile interpolates exactly as comps.quantile does", () => {
  assert.equal(app.quantile([1, 2, 3, 4], 0.25), 1.75);
  assert.equal(app.median([1, 2, 3, 4]), 2.5);
  assert.equal(app.median([5]), 5);
  assert.equal(app.median([]), null);
});

test("the distance is the same great circle comps.haversine_km measures", () => {
  // comps.haversine_km on the same two points, to the last digit Python prints.
  const km = app.haversineKm(43.6534, -79.3839, 43.2506661, -79.9335818);
  assert.equal(km, 63.04142184710412);
  assert.equal(app.haversineKm(43.25, -79.87, 43.25, -79.87), 0);
});

test("a bedroom count reads the way the tool writes it", () => {
  assert.equal(app.bedsLabel({ b: 0 }), "bachelor");
  assert.equal(app.bedsLabel({ b: 0, bd: 1 }), "0+den");
  assert.equal(app.bedsLabel({ b: 2 }), "2");
  assert.equal(app.bedsLabel({ b: 2, bd: 1 }), "2+den");
  assert.equal(app.bedsLabel({ b: null }), "?");
});

test("the address retry ladder is comps.address_variants", () => {
  const variants = app.addressVariants("201 Melville Street, Dundas, ON");
  assert.deepEqual(variants.map((v) => v.query), [
    "201 Melville Street, Dundas, ON",
    "201 Melville Street, Hamilton, ON",
    "Melville Street, Dundas, ON",
    "Melville Street, Hamilton, ON",
  ]);
  assert.deepEqual(variants.map((v) => v.approximate), [false, false, true, true]);
});

test("routing reads the geocoder's own city and county", () => {
  assert.equal(app.routeRegion({ city: "Toronto" }).region, "toronto");
  assert.equal(app.routeRegion({ town: "Oakville", county: "Halton Region" }).region, "halton");
  const missed = app.routeRegion({ city: "Guelph", county: "Wellington County" });
  assert.equal(missed.region, null);
  assert.match(missed.error, /outside the six regions/);
});

test("nothing an ad wrote can become markup", () => {
  const nasty = { i: "1", u: "https://x/<script>", t: '<img src=x onerror="1">',
    r: 2000, a: 2000, b: 2, ba: "1", k: "apartment", l: "none", p: "?",
    inc: "none", la: 43.25, lo: -79.87, n: "<b>hood</b>", by: "landlord", d: 1 };
  const html = app.renderResults(
    { spec: { beds: 2, class: "apartment", radius_km: 3, beds_slack: 0, rent: null,
      label: "<b>somewhere</b>", regions: ["hamilton"] },
      picked: [Object.assign({ dist: 0.5 }, nasty)], unknown: [], grid: [], hint: null },
    { label: "Hamilton", reachable: 1, advertised: 1, capped: false, tally: [["parsed", 1]] },
    "2026-08-30");
  assert.ok(!html.includes("<script>"));
  assert.ok(!html.includes("<img src=x"));
  assert.ok(!html.includes("<b>hood</b>"));
  assert.ok(html.includes("&lt;b&gt;hood&lt;/b&gt;"));
});
