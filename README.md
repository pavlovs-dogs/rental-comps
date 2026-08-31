# Rental comps

**https://pavlovs-dogs.github.io/rental-comps/**

Type an address, say how many bedrooms and what kind of place, and the page
tells you what comparable rentals nearby are asking — with a link to every ad it
counted. It covers Toronto, Peel, York, Halton, Durham and Hamilton.

## Two things worth knowing before you trust a number

1. **Kijiji only shows the 4,000 most recent ads in a region.** Toronto
   advertises over 7,000, so a third of them cannot be reached at all, and the
   ones that can are the recently posted or bumped ones. When that is biting,
   the page says so in the headline, with the actual counts.
2. **The listings are a day old at most.** They are downloaded fresh every
   morning at 6 am Toronto time. The page prints the date it is working from.

Asking rents are what landlords *want*, not what places rent for. "Est. all-in"
adds a month of each utility the ad says is **not** included ($90 heat, $110
hydro, $40 water, $70 internet); an ad that says nothing about a utility is not
charged for it, and the page counts how many ads those are.

## Running it here

```sh
uv run comps.py --address "14 Butty Place, Hamilton, ON" --beds 3 --class whole
uv run comps.py fetch --regions toronto        # just download a feed
uv run comps.py export --out site/data         # the data files the website reads
uv run web.py                                  # the same thing as a local website
```

`web.py` opens http://127.0.0.1:8765 and listens on this computer only. The
first question of the day about a region downloads that region's whole feed — a
minute for Hamilton, three for Toronto — and the page shows how far along it is.
Reports land in `comps/`, saved feeds in `data/raw/`; neither is committed.

## The tests

```sh
uv run test_comps.py            # the tool
uv run test_web.py              # the local website
node --test site/app.test.mjs   # the published page agrees with the tool
```

The third one needs `site/data` to exist, so run `uv run comps.py fetch` and
`uv run comps.py export` first. It compares the JavaScript page's answers
against numbers Python worked out for the same day, recorded in
`tests/expected/` by `uv run comps.py export-expected`.

## How the daily job works

Every morning at 6 am Toronto time, `.github/workflows/refresh.yml` downloads
all six rental feeds a page at a time and runs `comps.py export`, which writes
one small file per region holding just the fields the page prints — never an
ad's description. It then runs the tool's own tests and publishes the `site/`
folder to GitHub Pages, so the website is a plain folder of HTML, JavaScript,
CSS and data with no server behind it. Nothing is committed back to the repo:
each morning's listings replace the previous morning's.

Listings come from [Kijiji](https://www.kijiji.ca/); addresses are located by
[OpenStreetMap Nominatim](https://nominatim.org/).
