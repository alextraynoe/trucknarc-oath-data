# trucknarc-oath-data

Two daily-refreshed snapshots TruckNarcAI downloads instead of making a live, per-draft Socrata
query every time — both raw-deflate compressed, not gzip (see each fetch script for why).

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

Active FMCSA-registered carriers in NY/NJ/CT/PA (the FMCSA Company Census File, `az4n-8mr2` on
data.transportation.gov) — scoped to those four states (285K of ~2.25M nationally active
carriers) since that covers the overwhelming majority of real NYC-idling-complaint matches. A
company genuinely registered further away still works via `FMCSAClient`'s live fallback query;
this just makes the common case instant and free. Has full street addresses when a USDOT/name
actually matches — unlike the OATH snapshot above.

## Refreshing

Both fetches run daily via `.github/workflows/refresh.yml` (NYC's own bulk sync for the idling
dataset runs about once a day, so there's no real freshness loss vs. the live API; FMCSA's
census changes far less often but costs nothing to check on the same schedule). Each fetch
script validates NYC/FMCSA's response shape and refuses to write/commit a broken result (see
12/8/2026 in each script's own comments for exactly what that was protecting against, after two
runs of `fetch.py` silently corrupted the live idling-violations file before this existed) — a
failure in one leaves that file exactly as it was, and doesn't block the other from refreshing.

To force a refresh outside the daily schedule: Actions tab → "Refresh data snapshots" → Run
workflow.
