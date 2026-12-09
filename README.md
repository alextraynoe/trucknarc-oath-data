# trucknarc-oath-data

Three small SQLite files, each its own source, each small enough to commit straight to git —
`oath.sqlite`, `ny_corporations.sqlite`, `nj_licenses.sqlite` — built and incrementally
maintained by `scripts/db.py` and the three `fetch_*.py` scripts below. TruckNarcAI downloads
and opens each directly (GRDB), no JSON decode, no full-dataset array held in memory on-device.
That matters: decoding the old multi-hundred-thousand-row JSON blobs into memory was crashing
the app on lower-RAM devices (iPhone XR), diagnosed via on-device crash logs 12/9/2026, every
single one rooted in a `*SnapshotService` JSON decode. `oath_idling` carries precomputed,
indexed `plate_normalized`/`plate_state` columns (parsed from `violation_details` the same way
`PriorOffense.parsePlate` does on-device) so a plate lookup is an indexed query, not a per-row
regex scan; `ny_corporations` carries an indexed `name_normalized` column the same way.

**Deliberately three files, not one.** An earlier version of this pipeline bundled everything
(plus a fourth, FMCSA) into one combined `data.sqlite`. That was a mistake: OATH changes daily
but the others barely do, and with everything in one file, a phone had to re-download the WHOLE
thing every single day just because OATH's slice of it changed. Three independent files, each
with its own ETag, means a normal day only re-downloads the one thing that actually changed
(OATH); the others sit on their last-downloaded copy until THEY change — see
`LocalDataStore.swift` on the app side.

**FMCSA is not one of these three, on purpose.** It used to be — 2.25M rows nationwide, ~146MB
compressed, the single biggest reason this pipeline kept growing (too big for git -> a GitHub
Release -> too big to ship raw -> compress -> still a bulk re-download every time it changed).
TruckNarcAI now looks FMCSA carriers up live, per company, directly against
`data.transportation.gov` (see `FMCSAClient.swift`) instead of mirroring the whole registry — a
company lookup is a handful of rows over the network, never a multi-million-row download+decode,
and it's resilient the same way the app's live fallbacks always were: no local snapshot to go
stale or crash on, just a small request that either succeeds or doesn't.

Compressed with `scripts/pack_db.py`/`unpack_db.py` (raw deflate, wbits=-15 — same convention as
every `.json.deflate` file this repo used before SQLite, chosen so Apple's Compression framework
on the TruckNarcAI side decodes it with no header-stripping code). Measured sizes: `oath.sqlite`
24.5MB, `ny_corporations.sqlite` 48.2MB, `nj_licenses.sqlite` 15.4MB — all comfortably under
GitHub's 100MB per-file git limit, so each is just a normal git-committed file, same as the old
snapshots always were. No GitHub Release, no Git LFS, nothing extra.

Incremental: OATH (by `ticket_number`) and NY corporations (by `dos_id`) each use Socrata's own
`$order` column as a stable cursor — every run after the first only fetches and UPSERTs rows past
the last one already ingested, recorded in each file's own `sync_state` table. NJ licenses has no
such cursor (a full Playwright scrape is the only option each time), so its table is fully
replaced every run instead.

## `oath.sqlite`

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

## `ny_corporations.sqlite`

NY State Department of State's "Active Corporations: Beginning 1800" dataset (`347w-7jig` on
data.ny.gov, ~829K active NY corporations/LLCs, domestic and foreign-qualified). Prefers each
entity's `location_address` (actual place of business) over `dos_process_address` (registered-
agent-for-service address, sometimes just a mail drop) when both exist. A free, local address
source for companies that aren't FMCSA-registered motor carriers at all (e.g. a landlord,
retailer, or contractor whose own employee happened to be driving the truck).

## `nj_licenses.sqlite`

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

## FMCSA (live lookup, no local file)

Active FMCSA-registered carriers nationwide (the FMCSA Company Census File, `az4n-8mr2` on
data.transportation.gov). `FMCSAClient.swift` queries this directly — by USDOT number, or by
name with zip/city/state narrowing — with one retry on a flaky request. No snapshot of this
dataset is built or committed here anymore (see above for why).

## Refreshing

All three fetches run daily via `.github/workflows/refresh.yml` — this is an upstream, free
(GitHub Actions) refresh only, not something a phone does daily; see `LocalDataStore.swift` for
the app's own, much slower check cadence. NYC's own bulk sync for the idling dataset runs about
once a day, so there's no real freshness loss vs. the live API; the other two change far less
often but cost nothing to check on the same schedule. Each fetch script validates its source's
response shape and refuses to write/commit a broken result (see 12/8/2026 in each script's own
comments for exactly what that was protecting against, after two runs of `fetch.py` silently
corrupted the live idling-violations file before this existed) — a failure in one leaves that
file exactly as it was, and doesn't block the others from refreshing.

To force a refresh outside the daily schedule: Actions tab → "Refresh data snapshots" → Run
workflow.
