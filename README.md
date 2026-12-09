# trucknarc-oath-data

Four daily-refreshed snapshots TruckNarcAI downloads instead of making a live, per-draft Socrata
(or site-specific) query every time — all raw-deflate compressed, not gzip (see each fetch
script for why).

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
