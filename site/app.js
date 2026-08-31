// The public rental-comps page.
//
// Everything below the "the page" divider talks to the browser; everything above
// it is arithmetic, exported so `node --test site/app.test.mjs` can check it
// against numbers comps.py worked out for the same day. The rule this file lives
// by: any number a visitor reads must equal the number the command-line tool
// prints, to the dollar. Where Python and JavaScript disagree about arithmetic
// (Python rounds a half to the even neighbour; JavaScript rounds it up), Python
// wins and this file imitates it.

export const CONFIG = {
  RADIUS_KM: 3.0,
  BEDS_SLACK: 0,
  MAX_AGE_DAYS: 45,
  MIN_COMPS: 5,
  SENSITIVITY_RADII: [1.0, 2.0, 3.0, 5.0],
  UTILITY_COST: { heat: 90, hydro: 110, water: 40, internet: 70 },
  GEO_SLEEP_MS: 1100,
  TITLE_CHARS: 48,
};

export const REGIONS = {
  toronto: { label: "City of Toronto" },
  peel: { label: "Mississauga / Peel" },
  york: { label: "Markham / York" },
  halton: { label: "Oakville / Halton" },
  durham: { label: "Oshawa / Durham" },
  hamilton: { label: "Hamilton" },
};

export const EDGE_NEIGHBOURS = {
  toronto: { north: ["york"], west: ["peel"], east: ["durham"], south: [] },
  peel: { north: [], west: ["halton"], east: ["toronto", "york"], south: [] },
  york: { north: [], west: ["peel"], east: ["durham"], south: ["toronto"] },
  halton: { north: [], west: ["hamilton"], east: ["peel"], south: [] },
  durham: { north: [], west: ["toronto", "york"], east: [], south: [] },
  hamilton: { north: ["halton"], west: [], east: ["halton"], south: [] },
};

export const CITY_TO_REGION = { toronto: "toronto", hamilton: "hamilton" };
export const COUNTY_TO_REGION = {
  "peel region": "peel", "york region": "york", "halton region": "halton",
  "durham region": "durham", "regional municipality of peel": "peel",
  "regional municipality of york": "york",
  "regional municipality of halton": "halton",
  "regional municipality of durham": "durham",
};

// Amalgamated towns the geocoder does not know by name; retry as the city.
export const TOWN_SWAP = {
  dundas: "Hamilton", ancaster: "Hamilton", "stoney creek": "Hamilton",
  waterdown: "Hamilton", flamborough: "Hamilton", binbrook: "Hamilton",
  scarborough: "Toronto", etobicoke: "Toronto", "north york": "Toronto",
  "east york": "Toronto", weston: "Toronto", leaside: "Toronto",
  thornhill: "Vaughan", malton: "Mississauga", streetsville: "Mississauga",
  "port credit": "Mississauga", unionville: "Markham",
};

export const CLASS_WORDS = {
  whole: "whole homes (house / townhouse / duplex)",
  apartment: "apartments and condos",
  split: "split units (basement / main-floor / upper)",
};
export const CLASS_WORD_ONE = {
  whole: "whole home (house / townhouse / duplex)",
  apartment: "apartment or condo",
  split: "split unit (basement / main-floor / upper)",
};

// ------------------------------------------------------------------- numbers

/** Python's `format(x, f".{digits}f")`: a half rounds to the EVEN neighbour. */
export function fixed(x, digits) {
  const scale = Math.pow(10, digits);
  const scaled = x * scale;
  const below = Math.floor(scaled);
  if (scaled - below === 0.5) {                       // the tie Python breaks differently
    const even = below % 2 === 0 ? below : below + 1;
    return (even / scale).toFixed(digits);
  }
  return x.toFixed(digits);
}

/** Python's round(): a half goes to the even neighbour, so 12.5 is 12. */
export function roundHalfEven(x) {
  return Number(fixed(x, 0));
}

/** Thousands separators, as Python's `{:,}` writes them. */
export function group(text) {
  const [whole, part] = String(text).split(".");
  const sign = whole.startsWith("-") ? "-" : "";
  const digits = sign ? whole.slice(1) : whole;
  return sign + digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (part ? "." + part : "");
}

/** comps._money: "$2,450", and "" for a number nobody could work out. */
export function money(value) {
  if (value === null || value === undefined || Number.isNaN(value)) return "";
  return "$" + group(fixed(value, 0));
}

export function fmtInt(value) {
  return group(String(value));
}

/** Python's "%g": 3.0 prints as 3, 2.5 as 2.5. */
export function g(value) {
  return String(Number(value));
}

export function haversineKm(lat1, lon1, lat2, lon2) {
  const r = 6371.0088;
  const rad = Math.PI / 180;
  const p1 = lat1 * rad, p2 = lat2 * rad;
  const dp = p2 - p1, dl = (lon2 - lon1) * rad;
  const a = Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
  return 2 * r * Math.asin(Math.sqrt(a));
}

/** comps.quantile: interpolates between the two neighbouring values. */
export function quantile(values, q) {
  const xs = values.filter((v) => v !== null && v !== undefined).slice().sort((a, b) => a - b);
  if (!xs.length) return null;
  if (xs.length === 1) return xs[0];
  const pos = q * (xs.length - 1);
  const low = Math.floor(pos);
  const high = Math.min(low + 1, xs.length - 1);
  return xs[low] + (xs[high] - xs[low]) * (pos - low);
}

export function median(values) {
  return quantile(values, 0.5);
}

/** comps.percentile_of: the share of comps asking strictly less, as a percent. */
export function percentileOf(value, values) {
  const xs = values.filter((v) => v !== null && v !== undefined);
  if (!xs.length || value === null || value === undefined) return null;
  const below = xs.filter((v) => v < value).length;
  return roundHalfEven((100 * below) / xs.length);
}

export function ordinal(n) {
  if (n % 100 >= 10 && n % 100 <= 20) return `${n}th`;
  return `${n}${({ 1: "st", 2: "nd", 3: "rd" })[n % 10] || "th"}`;
}

// ------------------------------------------------------------- picking comps

/** comps.beds_label, rebuilt from the two exported fields. */
export function bedsLabel(ad) {
  if (ad.b === null || ad.b === undefined) return "?";
  if (ad.bd) return `${ad.b}+den`;
  return ad.b === 0 ? "bachelor" : String(ad.b);
}

/**
 * The ads a question is asked of: fresh enough, with the distance worked out.
 *
 * comps.prepare() applies the age cut for the whole run before anything is
 * picked, so this does too — and in the file's own order, because both sides
 * break ties on all-in cost by leaving equal ads where they were.
 */
export function prepared(ads, point) {
  const out = [];
  for (const ad of ads) {
    if (ad.d !== null && ad.d !== undefined && ad.d > CONFIG.MAX_AGE_DAYS) continue;
    const dist = (point && ad.la !== null && ad.la !== undefined
      && ad.lo !== null && ad.lo !== undefined)
      ? haversineKm(point[0], point[1], ad.la, ad.lo) : null;
    out.push(Object.assign({}, ad, { dist }));
  }
  return out;
}

/** comps.nearby: distance, bedrooms and (if asked) laundry in the unit. */
export function nearby(rows, spec, radius, slack) {
  const r = radius === undefined ? spec.radius_km : radius;
  const s = slack === undefined ? spec.beds_slack : slack;
  return rows.filter((row) => {
    if (row.dist === null || row.dist > r) return false;
    if (row.b === null || row.b === undefined || Math.abs(row.b - spec.beds) > s) return false;
    if (spec.in_unit_laundry && row.l !== "in unit") return false;
    return true;
  });
}

const byAllIn = (a, b) => (a.a || 0) - (b.a || 0);      // stable, as Python's sort is

export function selectComps(rows, spec) {
  const near = nearby(rows, spec);
  return {
    picked: near.filter((r) => r.k === spec.class).sort(byAllIn),
    unknown: near.filter((r) => r.k === "unknown").sort(byAllIn),
  };
}

export function sensitivity(rows, spec) {
  return CONFIG.SENSITIVITY_RADII.map((radius) => {
    const row = { radius };
    for (const [label, slack] of [["exact", 0], ["pm1", 1]]) {
      const picked = nearby(rows, spec, radius, slack).filter((r) => r.k === spec.class);
      row[label] = { n: picked.length, median: median(picked.map((r) => r.r)) };
    }
    return row;
  });
}

/**
 * comps.boundary_hint: warn when the address sits near the edge of the feed.
 *
 * The box is measured in Python (1st to 99th percentile of the ads' own map
 * points) and shipped in index.json, so both sides draw the same rectangle.
 */
export function boundaryHint(point, box, radiusKm, region) {
  const sides = EDGE_NEIGHBOURS[region];
  if (!point || !sides || !box || box.length !== 4) return null;
  const [minLat, maxLat, minLon, maxLon] = box;
  const [lat, lon] = point;
  const perDegLat = 111.32;
  const perDegLon = 111.32 * Math.cos((lat * Math.PI) / 180);
  const edges = {
    south: Math.abs(lat - minLat) * perDegLat,
    north: Math.abs(maxLat - lat) * perDegLat,
    west: Math.abs(lon - minLon) * perDegLon,
    east: Math.abs(maxLon - lon) * perDegLon,
  };
  const close = Object.entries(edges)
    .filter(([name, d]) => d <= radiusKm && (sides[name] || []).length)
    .sort((a, b) => a[1] - b[1] || (a[0] < b[0] ? -1 : 1));
  if (!close.length) return null;
  const where = close.map(([name]) => name).join(", ");
  const neighbours = [...new Set(close.flatMap(([name]) => sides[name]))].sort();
  return `This address is within ${g(radiusKm)} km of the ${where} edge of the `
    + `${REGIONS[region].label} feed, so some comps may be filed under a `
    + "neighbouring region. To include them: "
    + `\`--regions ${region},${neighbours.join(",")}\`.`;
}

/** comps.coverage_note, for the single feed this page searches. */
export function coverageNote(cov) {
  if (!cov || !cov.capped || !cov.advertised) return null;
  const days = cov.oldest_bump_days;
  const age = days === null || days === undefined
    ? "they are the most recent ones"
    : `the oldest one we can see was bumped ${days} day${days !== 1 ? "s" : ""} ago`;
  return `Kijiji only lets us see the ${fmtInt(cov.reachable)} most recently posted or `
    + `bumped ads in this region (it has ${fmtInt(cov.advertised)}); ${age}, so older `
    + "listings that nobody bumped are not in these numbers.";
}

export function coverageFooter(cov) {
  if (!cov || !cov.advertised) return null;
  return `Ads reachable in each feed: ${cov.label} ${fmtInt(cov.reachable)} `
    + `of ${fmtInt(cov.advertised)}.`;
}

/** comps.headline, word for word, `**bold**` markers and all. */
export function headline(picked, spec, hint, cov) {
  const bedsWord = spec.beds === 0 ? "bachelor" : `${spec.beds}-bed`;
  const n = picked.length;
  const note = coverageNote(cov);
  const kind = (n === 1 ? CLASS_WORD_ONE : CLASS_WORDS)[spec.class] || spec.class;
  const lead = `**n = ${n}** comparable ${bedsWord} ${kind} within ${g(spec.radius_km)} km `
    + `of ${spec.label} (feed: ${spec.regions.join(", ")}).`;
  if (n === 0) {
    const lines = [lead + " **No comps at all** — widen the radius or the bedroom count; "
      + "the sensitivity table below shows what that buys."];
    if (note) lines.push(note);
    return lines;
  }
  const asking = picked.map((r) => r.r);
  const allin = picked.map((r) => r.a);
  const lines = [
    lead,
    `Asking: median ${money(median(asking))}, middle half `
    + `${money(quantile(asking, 0.25))}–${money(quantile(asking, 0.75))}, `
    + `range ${money(asking.reduce((a, b) => (b < a ? b : a)))}`
    + `–${money(asking.reduce((a, b) => (b > a ? b : a)))}. `
    + `Est. all-in: median ${money(median(allin))}.`,
  ];
  if (spec.rent !== null && spec.rent !== undefined) {
    const pct = percentileOf(spec.rent, asking);
    lines.push(`Your ${money(spec.rent)} sits at the **${ordinal(pct)} percentile** `
      + `of asking rent — ${pct}% of these comps ask less.`);
  }
  if (n < CONFIG.MIN_COMPS) {
    lines.splice(1, 0, `**Only ${n} comp${n !== 1 ? "s" : ""} — too few to trust a `
      + "median. Read the sensitivity table below instead.**");
  }
  if (hint) lines.push(hint);
  if (note) lines.push(note);
  return lines;
}

/** The whole question: the same shape comps.answer() hands back. */
export function answer(ads, spec, meta) {
  const rows = prepared(ads, spec.point);
  const { picked, unknown } = selectComps(rows, spec);
  return {
    spec,
    picked,
    unknown,
    grid: sensitivity(rows, spec),
    hint: boundaryHint(spec.point, meta && meta.box, spec.radius_km, spec.regions[0]),
  };
}

// -------------------------------------------------------- address -> map point

const HOUSE_NUMBER_RE = /^\s*\d+[a-zA-Z]?\s*(-\s*)?/;

function escapeRe(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** comps.address_variants: as typed, town swapped for its city, then no house number. */
export function addressVariants(address) {
  const out = [];
  const seen = new Set();
  const add = (query, approximate) => {
    const trimmed = query.trim();
    const key = trimmed.toLowerCase();
    if (trimmed && !seen.has(key)) {
      seen.add(key);
      out.push({ query: trimmed, approximate });
    }
  };
  let swapped = null;
  for (const town of Object.keys(TOWN_SWAP).sort((a, b) => b.length - a.length)) {
    const re = new RegExp(`\\b${escapeRe(town)}\\b`, "i");
    if (re.test(address)) {
      swapped = address.replace(new RegExp(`\\b${escapeRe(town)}\\b`, "ig"), TOWN_SWAP[town]);
      break;
    }
  }
  add(address, false);
  if (swapped) add(swapped, false);
  add(address.replace(HOUSE_NUMBER_RE, ""), true);
  if (swapped) add(swapped.replace(HOUSE_NUMBER_RE, ""), true);
  return out;
}

/** comps.route: which feed covers a point, from the geocoder's own city/county. */
export function routeRegion(parts) {
  const p = parts || {};
  const city = (p.city || p.town || p.municipality || p.village || "").trim().toLowerCase();
  const county = (p.county || "").trim().toLowerCase();
  if (CITY_TO_REGION[city]) return { region: CITY_TO_REGION[city] };
  if (COUNTY_TO_REGION[county]) return { region: COUNTY_TO_REGION[county] };
  const found = `city=${p.city || p.town || "-"}, county=${p.county || "-"}`;
  return { region: null, error: `That address is outside the six regions this page knows `
    + `(${found}). Pick the feed yourself under "More settings" and search again.` };
}

// ----------------------------------------------------------------- the page

export function esc(text) {
  return String(text === null || text === undefined ? "" : text)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
}

/** web.py's _rich: escape, then turn the report's **bold** and `code` into HTML. */
export function rich(text) {
  return esc(text)
    .replace(/\*\*([\s\S]+?)\*\*/g, "<strong>$1</strong>")
    .replace(/`([\s\S]+?)`/g, "<code>$1</code>");
}

const TABLE_COLUMNS = [
  ["ad", false], ["asking", true], ["est. all-in", true], ["beds", false],
  ["baths", false], ["ft²", true], ["kind", false], ["laundry", false],
  ["parking", false], ["included", false], ["km", true],
  ["neighbourhood", false], ["listed by", false], ["posted", false],
];

function adLink(ad, inner) {
  if (!ad.u) return inner;
  return `<a href="${esc(ad.u)}" target="_blank" rel="noopener noreferrer" `
    + `title="${esc(ad.t || "")}">${inner}</a>`;
}

function titleCell(ad) {
  let title = (ad.t || "").trim() || "ad";
  const chars = Array.from(title);
  if (chars.length > CONFIG.TITLE_CHARS) {
    title = chars.slice(0, CONFIG.TITLE_CHARS - 1).join("").replace(/\s+$/, "") + "…";
  }
  return adLink(ad, esc(title));
}

function cells(ad) {
  const age = ad.d;
  return [
    titleCell(ad),
    adLink(ad, esc(money(ad.r))),
    esc(money(ad.a)),
    esc(bedsLabel(ad)),
    esc(ad.ba),
    ad.sf ? group(fixed(ad.sf, 0)) : "",
    esc(ad.k || ""),
    esc(ad.l),
    esc(ad.p),
    esc(ad.inc),
    ad.dist === null || ad.dist === undefined ? "" : fixed(ad.dist, 1),
    esc(ad.n || ""),
    esc(ad.by),
    age === 0 ? "today" : (age === null || age === undefined ? "?" : `${age}d ago`),
  ];
}

function table(rows) {
  if (!rows.length) return "<p>None.</p>";
  const head = TABLE_COLUMNS.map(([name, num]) =>
    num ? `<th class="num">${esc(name)}</th>` : `<th>${esc(name)}</th>`).join("");
  const body = rows.map((row) => {
    const tds = cells(row).map((cell, i) =>
      TABLE_COLUMNS[i][1] ? `<td class="num">${cell}</td>` : `<td>${cell}</td>`).join("");
    return `<tr>${tds}</tr>`;
  }).join("");
  return `<div class="wrap"><table><thead><tr>${head}</tr></thead>`
    + `<tbody>${body}</tbody></table></div>`;
}

function gridTable(grid, spec) {
  const bedsWord = spec.beds === 0 ? "bachelor" : `${spec.beds} bed`;
  const head = `<tr><th>radius</th><th class="num">n (exactly ${esc(bedsWord)})</th>`
    + `<th class="num">median asking</th><th class="num">n (±1 bed)</th>`
    + `<th class="num">median asking</th></tr>`;
  const rows = grid.map((row) => {
    const mark = Math.abs(row.radius - spec.radius_km) < 1e-9 ? " ←" : "";
    return `<tr><td>${g(row.radius)} km${mark}</td>`
      + `<td class="num">${row.exact.n}</td>`
      + `<td class="num">${esc(money(row.exact.median))}</td>`
      + `<td class="num">${row.pm1.n}</td>`
      + `<td class="num">${esc(money(row.pm1.median))}</td></tr>`;
  }).join("");
  return `<div class="wrap"><table><thead>${head}</thead><tbody>${rows}</tbody></table></div>`;
}

/** web.py's render_results, in the same order and the same words. */
export function renderResults(found, meta, date) {
  const { spec, picked, unknown } = found;
  const bedsWord = spec.beds === 0 ? "bachelor" : `${spec.beds}-bed`;
  const title = `${bedsWord} ${spec.class} near ${spec.label}`;

  const headLines = headline(picked, spec, found.hint, meta)
    .map((line) => `<p>${rich(line)}</p>`).join("");
  const approximate = spec.approximate
    ? '<p class="note">The exact house number was not found, so the map point is the '
      + "street, not the address — distances are approximate.</p>" : "";

  const sqfts = picked.filter((r) => r.sf).map((r) => r.a / r.sf);
  const perFt = sqfts.length
    ? `<p class="note">Median all-in cost per square foot: $${fixed(median(sqfts), 2)} `
      + `(over the ${sqfts.length} comp${sqfts.length !== 1 ? "s" : ""} that gave a size).</p>`
    : "";
  const blind = picked.filter((r) => r.ur).length;
  const blindNote = blind
    ? `<p class="note">${blind} of ${picked.length} said nothing about utilities, `
      + "so their all-in estimate is just the asking rent.</p>" : "";

  const tally = (meta.tally || []).slice()
    .map((pair, i) => [pair, i])
    .sort((a, b) => (b[0][1] - a[0][1]) || (a[1] - b[1]))
    .map(([pair]) => `${pair[0]} ${pair[1]}`).join(", ");
  const reach = coverageFooter(meta);
  const reachNote = reach ? `<p class="note">${esc(reach)}</p>` : "";
  const allInNote = "All-in = asking rent + "
    + Object.entries(CONFIG.UTILITY_COST).map(([k, v]) => `$${v} ${k}`).join(" + ")
    + " for whichever the ad marks as <em>not</em> included. An ad that says "
    + "nothing about a utility is not charged for it.";

  return `<h1>${esc(title)}</h1>
<p class="sub">Feed: ${esc(spec.regions.join(", "))} · ${esc(date)}</p>
${headLines}${approximate}
<h2>The ${picked.length} comp${picked.length !== 1 ? "s" : ""}</h2>
${table(picked)}${perFt}${blindNote}
<h2>If we widen the net</h2>
<p class="note">The honest check on the headline: how many comps, and what median, at each
radius and bedroom tolerance.</p>
${gridTable(found.grid, spec)}
<h2>Unclassified nearby (${unknown.length})</h2>
<p class="note">Same bedrooms, same radius, but the ad never says what kind of unit it is.
These are in <strong>no</strong> statistic above — check them by hand.</p>
${table(unknown)}
<hr>
<p class="note">Where the ads came from: ${esc(tally)}.</p>
${reachNote}
<p class="note">${allInNote}</p>
<p class="links"><a href="#" id="new-search">New search</a></p>`;
}

// ------------------------------------------------------------- the query string

export function specFromParams(params) {
  const get = (name) => (params.get(name) || "").trim();
  const address = get("address");
  if (!address) throw new Error("Type an address first, e.g. 14 Butty Place, Hamilton, ON.");

  const bedsText = get("beds");
  const beds = Number(bedsText);
  if (!/^\d+$/.test(bedsText) || !Number.isInteger(beds) || beds < 0 || beds > 5) {
    throw new Error("Bedrooms has to be a whole number from 0 to 5 (0 = bachelor).");
  }
  const klass = get("class");
  if (!CLASS_WORDS[klass]) {
    throw new Error("Pick a kind of unit: whole home, apartment or split unit.");
  }
  const rentText = get("rent").replace(/,/g, "").replace(/^\$/, "");
  let rent = null;
  if (rentText) {
    rent = Number(rentText);
    if (!Number.isFinite(rent)) throw new Error(`Your rent has to be a number; "${rentText}" is not one.`);
  }
  const radiusText = get("radius_km");
  const radiusKm = radiusText ? Number(radiusText) : CONFIG.RADIUS_KM;
  if (!Number.isFinite(radiusKm)) {
    throw new Error(`Radius has to be a number of kilometres; "${radiusText}" is not one.`);
  }
  if (!(radiusKm > 0 && radiusKm <= 25)) throw new Error("Radius has to be between 0 and 25 km.");

  const slackText = get("beds_slack");
  if (!["", "0", "1"].includes(slackText)) {
    throw new Error("Bedroom slack is either 0 (exact) or 1 (±1 bedroom).");
  }
  const region = get("regions");
  if (region && !REGIONS[region]) {
    throw new Error(`There is no feed called ${region}; the ones this page publishes are `
      + `${Object.keys(REGIONS).join(", ")}.`);
  }
  return {
    beds,
    class: klass,
    radius_km: radiusKm,
    beds_slack: slackText ? Number(slackText) : CONFIG.BEDS_SLACK,
    in_unit_laundry: Boolean(get("in_unit_laundry")),
    rent,
    label: address,
    address,
    point: null,
    regions: region ? [region] : [],
  };
}

// ------------------------------------------------------------------- the page

const NOMINATIM = "https://nominatim.openstreetmap.org/search";

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * The address, looked up in the browser, with comps.geocode's retry ladder and
 * its one-lookup-a-second pace — OpenStreetMap runs the service for free and
 * asks for that.
 */
async function geocode(address) {
  const tried = [];
  const variants = addressVariants(address);
  for (let i = 0; i < variants.length; i += 1) {
    const { query, approximate } = variants[i];
    tried.push(query);
    if (i > 0) await sleep(CONFIG.GEO_SLEEP_MS);
    const url = `${NOMINATIM}?format=json&limit=1&countrycodes=ca&addressdetails=1`
      + `&q=${encodeURIComponent(query)}`;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`the address lookup answered ${resp.status}`);
    const results = await resp.json();
    if (results && results.length) {
      const hit = results[0];
      return {
        lat: Number(hit.lat), lon: Number(hit.lon),
        address: hit.address || {}, query, approximate,
      };
    }
  }
  throw new Error("Could not find that address. Tried:\n  " + tried.join("\n  ")
    + "\nCheck the spelling, or add the city and province.");
}

const dataCache = new Map();
let indexPromise = null;

function loadIndex() {
  if (!indexPromise) {
    indexPromise = fetch("data/index.json").then((r) => {
      if (!r.ok) throw new Error("the day's listings have not been published yet");
      return r.json();
    });
  }
  return indexPromise;
}

async function loadRegion(region) {
  if (!dataCache.has(region)) {
    dataCache.set(region, fetch(`data/${region}.json`).then((r) => {
      if (!r.ok) throw new Error("missing");
      return r.json();
    }));
  }
  return dataCache.get(region);
}

const el = (id) => document.getElementById(id);

function showMessage(text) {
  const box = el("message");
  box.textContent = text || "";
  box.hidden = !text;
}

function showForm(params) {
  el("results-panel").hidden = true;
  el("form-panel").hidden = false;
  if (!params) return;
  const set = (name, value) => { const node = el(name); if (node) node.value = value; };
  set("address", params.get("address") || "");
  set("beds", params.get("beds") || "");
  set("rent", params.get("rent") || "");
  set("radius_km", params.get("radius_km") || String(CONFIG.RADIUS_KM));
  set("beds_slack", params.get("beds_slack") || "0");
  set("regions", params.get("regions") || "");
  const klass = params.get("class");
  for (const node of document.querySelectorAll('input[name="class"]')) {
    node.checked = node.value === klass;
  }
  const laundry = document.querySelector('input[name="in_unit_laundry"]');
  if (laundry) laundry.checked = Boolean(params.get("in_unit_laundry"));
  if (params.get("radius_km") || params.get("beds_slack") === "1"
      || params.get("in_unit_laundry") || params.get("regions")) {
    el("more").open = true;
  }
}

function formParams() {
  const params = new URLSearchParams();
  const form = el("ask");
  for (const [name, value] of new FormData(form).entries()) {
    if (String(value).trim()) params.set(name, String(value).trim());
  }
  return params;
}

async function runSearch(params) {
  showMessage("");
  let spec;
  try {
    spec = specFromParams(params);
  } catch (err) {
    showForm(params);
    showMessage(err.message);
    return;
  }

  const button = el("go");
  button.disabled = true;
  button.textContent = "Looking…";
  try {
    const index = await loadIndex();
    const geo = await geocode(spec.address);
    spec.point = [geo.lat, geo.lon];
    spec.approximate = geo.approximate;
    if (!spec.regions.length) {
      const routed = routeRegion(geo.address);
      if (!routed.region) {
        showForm(params);
        el("more").open = true;
        showMessage(routed.error);
        return;
      }
      spec.regions = [routed.region];
    }
    const region = spec.regions[0];
    const meta = index.regions[region];
    if (!meta) {
      showForm(params);
      showMessage(`The listings for ${REGIONS[region].label} have not been published yet. `
        + "Try again after tomorrow morning's refresh, or pick another feed.");
      return;
    }
    const file = await loadRegion(region).catch(() => null);
    if (!file) {
      showForm(params);
      showMessage(`The listings for ${REGIONS[region].label} have not been published yet. `
        + "Try again after tomorrow morning's refresh, or pick another feed.");
      return;
    }
    const found = answer(file.ads, spec, meta);
    const panel = el("results-panel");
    panel.innerHTML = renderResults(found, Object.assign({}, meta, { region }), index.date);
    el("form-panel").hidden = true;
    panel.hidden = false;
    window.scrollTo(0, 0);
    const back = el("new-search");
    if (back) {
      back.addEventListener("click", (event) => {
        event.preventDefault();
        history.pushState({}, "", window.location.pathname);
        showForm(params);
      });
    }
  } catch (err) {
    showForm(params);
    showMessage(String(err && err.message ? err.message : err));
  } finally {
    button.disabled = false;
    button.textContent = "Find the comps";
  }
}

async function start() {
  const form = el("ask");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const params = formParams();
    history.pushState({}, "", `?${params.toString()}`);
    runSearch(params);
  });
  window.addEventListener("popstate", () => {
    const params = new URLSearchParams(window.location.search);
    if (params.get("address")) runSearch(params);
    else showForm(params);
  });

  loadIndex().then((index) => {
    el("last-date").textContent = index.date;
    const feeds = Object.values(index.regions).map((r) => r.label).join(", ");
    el("freshness").textContent = `Today's listings: ${feeds}. They are downloaded once a `
      + "day, at 6 am Toronto time.";
  }).catch(() => {
    el("freshness").textContent = "The day's listings have not been published yet.";
  });

  const params = new URLSearchParams(window.location.search);
  showForm(params);
  if (params.get("address")) await runSearch(params);
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  start();
}
