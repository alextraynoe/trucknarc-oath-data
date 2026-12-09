# trucknarc-oath-data

`data.sqlite` is the primary artifact: one SQLite file with four tables (`oath_idling`,
`fmcsa_carriers`, `ny_corporations`, `nj_licenses`) plus a `sync_state` table recording each
source's last-ingested cursor, built and incrementally maintained by `scripts/db.py` and the four
`fetch_*.py` scripts below. TruckNarcAI downloads and opens it directly (GRDB) — no JSON decode,
no full-dataset array held in memory on-device. That matters: decoding the old multi-hundred-
thousand-row JSON blobs into memory was crashing the app on lower-RAM devices (iPhone XR),
diagnosed via on-device crash logs 12/9/2026, every single one rooted in a `*SnapshotService`
JSON decode. `oath_idling` carries precomputed, indexed `plate_normalized`/`plate_state` columns
(parsed from `violation_details` the same way `PriorOffense.parsePlate` does on-device) so a plate
lookup is an indexed query, not a per-row regex scan; the three company tables carry an indexed
`name_normalized` column the same way.

Incremental: OATH (by `ticket_number`), NY corporations (by `dos_id`), and FMCSA (by
`dot_number`) each use Socrata's own `$order` column as a stable cursor — every run after the
first only fetches and UPSERTs rows past the last one already ingested, recorded in `sync_state`.
NJ licenses has no such cursor (a full Playwright scrape is the only option each time), so its
table is fully replaced every run instead.

**`data.sqlite` is NOT committed to git**, and the release asset is `data.sqlite.deflate`, not the
plain file. A single run already exceeds GitHub's 100MB per-file git limit once FMCSA's 2.25M
rows are loaded (741MB uncompressed with all four tables populated, growing), and a binary that
size changing daily would bloat repo history without bound regardless of the size limit — so it's
published instead as an asset on the `data-latest` GitHub Release (free, unlimited-bandwidth
download on a public repo, no Git LFS needed). It's also compressed before upload
(`scripts/pack_db.py`, raw deflate wbits=-15 — same convention as the four `.json.deflate` files
below, chosen so Apple's Compression framework on the TruckNarcAI side can decode it with no
header-stripping code): 741MB measured down to 255MB. That matters on a phone, which is
downloading this over a real cellular/wifi connection, not a CI runner's own network:

```
https://github.com/alextraynoe/trucknarc-oath-data/releases/download/data-latest/data.sqlite.deflate
```

Each workflow run downloads and unpacks (`scripts/unpack_db.py`) whatever was last published
there before fetching, so the incremental cursors in `sync_state` carry forward day to day, then
re-compresses and re-uploads the updated file to the same release tag.

The four `.json.deflate` files below are kept for now only as a bridge until TruckNarcAI ships
reading `data.sqlite` directly — they're small enough (compressed) to commit normally, but each
fetch script only rewrites its own on a full (first) fetch, not on an incremental run, so don't
expect them to track `data.sqlite` day-to-day once this has been running a while. All raw-deflate
compressed, not gzip (see each fetch script for why).

## `idling_violations.json.deflate`

NYC's OATH Hearings Division Case Status dataset (`jz4z-kudi` on data.cityofnewyork.us),
filtered to DEP §24-163 idling-charge rows only — the subset that can count as a "prior
offense" under 15 RCNY 43-01(5). Used for the plate prior-offense check and as one input to
company-address lookup.

Known gap: NYC's public dataset gives the respondent's house number, borough, and zip — never
a street, city, or state (confirmed 12/8/2026: it genuinely did have full street/city/state
fields as recently as April 2026, removed from the live API sometime after that — there's no
way to recover it for specific companies after the fact). TruckNarcAI fills the gap with a
one-off Claude+web-search lookup, only for a company that isn't already in Alex's own curated
lists and that FMCSA can't find either; the result is cached so it only ever happens once per
company.

## `fmcsa_carriers.json.deflate`

Active FMCSA-registered carriers **nationwide** (the FMCSA Company Census File, `az4n-8mr2` on
data.transportation.gov, ~2.25M rows). Was scoped to NY/NJ/CT/PA only (285K rows) until
12/8/2026, when testing against two weeks of Alex's real filings found that narrower scope was
silently missing big, extremely common NYC respondents — FedEx, UPS, ABF Freight, Home Depot,
Brinks, Budget Truck Rental — purely because their legal address is out of state, not because
they're unregistered. A company genuinely not in the snapshot still works via `FMCSAClient`'s
live fallback query; this just makes the common case instant and free. Has full street addresses
when a USDOT/name actually matches — unlike the OATH snapshot above.

## `ny_corporations.json.deflate`

NY State Department of State's "Active Corporations: Beginning 1800" dataset (`347w-7jig` on
data.ny.gov, ~829K active NY corporations/LLCs, domestic and foreign-qualified). Prefers each
entity's `location_address` (actual place of business) over `dos_process_address` (registered-
agent-for-service address, sometimes just a mail drop) when both exist. A free, comprehensive
NY-equivalent of the FMCSA snapshot for companies that aren't registered motor carriers at all
(e.g. a landlord, retailer, or contractor whose own employee happened to be driving the truck).

## `nj_licenses.json.deflate`

NJ has no free bulk equivalent of NY's DOS corporation registry — its actual corporate registry
(DORES) charges ~2.3 cents/record for bulk data with no free tier (confirmed via a live price
quote), and OpenCorporates has no free tier either. This is a narrower, supplementary source: NJ
Division of Consumer Affairs trade licenses (`mylicense.com`), for the specific trades a truck-
driving company or sole proprietor plausibly holds — confirmed free via a live "$0.00" charge
screen. Covers:
- **Business entities** for Home Improvement Contractors and Electrical Contractors (the only
  two of several candidate trades that actually have a business-entity license type in NJ — a
  full probe of all ~50 mylicense.com professions on 12/8/2026 confirmed none of the others
  (accounting, architecture, cosmetology, dentistry, engineering, cemetery, mortuary science,
  medical/pharmacy, real estate appraisal, etc.) are plausibly truck/idling-relevant). Electrical
  Contractors' business entities already include Telecom Contractor, Burglar Alarm Business,
  Fire Alarm Business, and Locksmith Business — those are License Types under this one
  profession, not separate professions.
- **Active individual licensees** for Electrical Contractors, HVACR, and Master Plumbers — those
  two latter trades have ZERO business entities in NJ (confirmed live: HVACR's business search
  returned 2 rows, both obvious test records; Master Plumbers returned 0) because they're
  licensed only to people, not companies, so a sole-proprietor plumber/HVAC tech/electrician
  driving his own truck would otherwise be invisible to this snapshot entirely. Home Improvement
  Contractors has no individual license category at all in NJ (confirmed: empty License Type
  dropdown, and the site genuinely 500s if you try anyway) — it's business-only, already fully
  covered above.

Built by driving mylicense.com's real multi-page download wizard with Playwright (ASP.NET
WebForms + `__VIEWSTATE`, not worth hand-replicating with raw HTTP) — see
`scripts/fetch_nj_licenses.py` for the exact flow and element IDs.

## Refreshing

All four fetches run daily via `.github/workflows/refresh.yml` (NYC's own bulk sync for the
idling dataset runs about once a day, so there's no real freshness loss vs. the live API; the
others change far less often but cost nothing to check on the same schedule). Each fetch script
validates its source's response shape and refuses to write/commit a broken result (see
12/8/2026 in each script's own comments for exactly what that was protecting against, after two
runs of `fetch.py` silently corrupted the live idling-violations file before this existed) — a
failure in one leaves that file exactly as it was, and doesn't block the others from refreshing.

To force a refresh outside the daily schedule: Actions tab → "Refresh data snapshots" → Run
workflow.
