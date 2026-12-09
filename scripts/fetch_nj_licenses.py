#!/usr/bin/env python3
"""
Pulls NJ Division of Consumer Affairs (mylicense.com) license records — both BUSINESS entities
and individual PERSON licensees — for trade categories relevant to trucking/idling complaints:
companies and sole proprietors likely to operate trucks in NYC but registered in NJ (Home
Improvement Contractors, Electrical Contractors, HVACR, Master Plumbers). Writes a trimmed JSON
snapshot, raw-deflate-compressed, to nj_licenses.json.deflate. This is a free, genuinely-no-cost
government source (confirmed via a live "$0.00" charge screen on 12/8/2026) that NJ otherwise has
no equivalent for — NJ's actual corporate registry (DORES) charges ~2.3 cents/record for bulk
data and has no free bulk option.

Does NOT cover NJ's elevator/fire-protection trades (not in mylicense.com's profession list) or
general NJ corporations with no DCA trade license — this is a supplementary address source for
specific trade categories, not a NY-DOS-equivalent. A full probe of all ~50 mylicense.com
professions (12/8/2026, tools/../nj_probe_professions.py) confirmed none of the OTHER professions
with a real business-entity license type (accountancy, architecture, cosmetology, dentistry,
engineering, cemetery, mortuary science, medical/pharmacy, real estate appraisal, etc.) are
plausibly truck/idling-relevant — Home Improvement Contractors + Electrical Contractors (which
already bundles Telecom Contractor / Burglar Alarm / Fire Alarm / Locksmith business entities as
its own License Types) is the complete relevant BUSINESS set.

HVACR and Master Plumbers have ZERO business entities in NJ (confirmed live: HVACR's business
search returned 2 rows, both obvious test records; Master Plumbers returned 0) — those trades are
licensed only to individual PEOPLE. Rather than drop them, this also pulls PERSON licensees (via
Search.aspx?facility=N) for all four trades, since a sole proprietor plumber/electrician/HVAC
tech/home-improvement installer driving his own truck is exactly the kind of respondent who'd
show up on an idling complaint under his own name, not a company name.

Street addresses were empirically confirmed present in the download
(addr_line_1/addr_line_2/addr_city/addr_state/addr_zipcode/addr_county) by actually downloading a
sample (Home Improvement Contractors business search, no city filter: 146,407 rows).

mylicense.com is an old ASP.NET WebForms app (postbacks, __VIEWSTATE) — rather than hand-
replicate that session state with raw HTTP (brittle, breaks on any markup change), this drives
the real multi-page wizard with Playwright, one (profession, facility) pair per browser page:
  1. GET  Verification_Bulk/Search.aspx?facility=Y|N
  2. select the Profession dropdown (facility=N also has License Type / License Status selects,
     left at "All"), click Search                          -> SearchResults.aspx
  3. click "Download List"                                  -> Confirmation.aspx ($0.00 charge)
  4. click "Continue"                                       -> PrefDetails.aspx
  5. click "Download"                                        -> pipe-delimited Data.txt download

Same pipe-delimited header and element IDs for both facility=Y and facility=N (confirmed live
12/8/2026) — no $select / field-selection step exists on PrefDetails either way.

Deliberately drops the email column (addr_email) — the app has no use for it and it's personal
data the snapshot doesn't need to carry. Deliberately drops issue_date (narrow use, adds bulk);
keeps expiration_date and license_status_name since "Expired"/"Closed" vs "Active" is the main
signal for whether an address is still current.

Positional arrays, not keyed objects — same reasoning as fetch_fmcsa.py / fetch_ny_corporations.py.
"""
import json
import re
import sys
import tempfile
import zlib
from pathlib import Path

from playwright.sync_api import sync_playwright

import db

BUSINESS_PROFESSIONS = [
    "Home Improvement Contractors",
    "Electrical Contractors",
]
# HVACR and Master Plumbers were tried and dropped from BUSINESS search (12/8/2026): under
# mylicense.com's business search their "License Type" dropdown is genuinely empty — those two
# trades are licensed only to individual people in NJ, not to companies (confirmed live: HVACR
# returned 2 rows, both clearly test/sample records — "CONSUMER AFFAIRS BUSINESS" and "MALONE'S
# TEST SITE" — and Master Plumbers returned 0). Home Improvement Contractors and Electrical
# Contractors are the only two of the four candidate trades that actually have a business-entity
# license type ("Home Improvement Business Contr" / "Electrical Business Permit"). Individuals in
# all four trades are still pulled below via PERSON_PROFESSIONS.

PERSON_PROFESSIONS = [
    "Electrical Contractors",
    "HVACR",
    "Master Plumbers",
]
# Home Improvement Contractors was tried and dropped from PERSON search (12/8/2026): its
# License Type dropdown under facility=N is completely empty (no individual license type exists
# at all — NJ's Home Improvement Contractor registration is business-only, even for a sole
# proprietor; confirmed from the business-search sample: "JACK DONNELLY SOLE PROPTIETOR DBA ..."
# already shows up there), and submitting it anyway 500s on PrefDetails.aspx even filtered down
# to License Status=Active — a genuine server-side limitation, not a result-set-size fluke (it
# 500'd both with "All" statuses and with just "Active"). Electrical Contractors / HVACR /
# Master Plumbers all have real individual license types confirmed live (e.g. "Class A
# Journeyman Electrician", "Master HVACR Contractor", "Master Plumber") and are kept.

# Filters person-search results to currently active licenses only. Narrower than the business
# search (which keeps Expired/Closed rows too) on purpose: individual trade licensees vastly
# outnumber business entities, and an "All" statuses person search for Home Improvement
# Contractors 500'd the server outright (see above) — Active-only is both the safer query and
# the more useful one for matching a CURRENT respondent's address.
PERSON_LICENSE_STATUS = "Active"

FIELDS = [
    "full_name", "profession_name", "license_type_name", "license_no",
    "expiration_date", "addr_line_1", "addr_line_2", "addr_city",
    "addr_state", "addr_zipcode", "addr_county", "license_status_name",
]
# Position of each field within mylicense.com's own pipe-delimited header — confirmed by
# actually downloading a sample file on 12/8/2026, not assumed.
SOURCE_HEADER = [
    "full_name", "first_name", "middle_name", "last_name", "name_suffix",
    "profession_name", "license_type_name", "license_no", "issue_date",
    "expiration_date", "addr_line_1", "addr_line_2", "addr_city", "addr_state",
    "addr_zipcode", "addr_county", "addr_email", "license_status_name",
]

MIN_PLAUSIBLE_ROWS = 50_000  # one profession (Home Improvement Contractors) alone was 146K


def fetch_profession(page, profession, facility: str, download_dir: Path) -> Path:
    # Exact element IDs confirmed 12/8/2026 by fetching each wizard page's live HTML — this
    # site's control IDs are stable (ASP.NET WebForms, not auto-generated ctl00$... names), and
    # identical whether facility=Y (business) or facility=N (person).
    # Person search pages themselves warn "the download may take a few minutes" for a large
    # profession — give every action on this page more room than Playwright's 30s default.
    page.set_default_timeout(120_000)
    page.goto(f"https://newjersey.mylicense.com/Verification_Bulk/Search.aspx?facility={facility}")
    # The profession <select> fires its own onchange postback; selecting it reloads the page
    # with License Type narrowed to that profession before Search is even clicked.
    page.select_option("#t_web_lookup__profession_name", value=profession)
    page.wait_for_load_state("networkidle")
    if facility == "N":
        # Person search also has a License Status select — narrowed to Active (see
        # PERSON_LICENSE_STATUS comment above re: an "All"-statuses 500 we hit).
        page.select_option("#t_web_lookup__license_status_name", value=PERSON_LICENSE_STATUS)
        page.wait_for_load_state("networkidle")
    page.click("#sch_button")
    page.wait_for_load_state("networkidle")

    page.click("#btnBulkDownLoad")
    page.wait_for_load_state("networkidle")

    page.click("#btnContinue")
    page.wait_for_load_state("networkidle")

    with page.expect_download() as dl_info:
        page.click("#sch_button")  # PrefDetails reuses the id "sch_button" for its Download button
    download = dl_info.value
    dest = download_dir / f"{facility}_{profession.replace(' ', '_').replace('/', '_')}.txt"
    download.save_as(dest)
    return dest


def parse_file(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return []
    header = [h.strip() for h in lines[0].split("|")]
    if header[:len(SOURCE_HEADER)] != SOURCE_HEADER:
        raise RuntimeError(f"{path.name}: unexpected header {header!r} — site format changed")

    idx = {name: i for i, name in enumerate(SOURCE_HEADER)}
    rows = []
    for line in lines[1:]:
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < len(SOURCE_HEADER):
            continue
        rows.append([parts[idx[f]] if f != "" else "" for f in FIELDS])
    return rows


def main():
    # Found 12/9/2026: hardcoded to one developer's local sandbox path, so every GitHub Actions
    # run crashed before scraping a single profession — `continue-on-error` in the workflow hid
    # it as an overall job "success". tempfile.gettempdir() resolves correctly anywhere.
    scratch = Path(tempfile.gettempdir()) / "nj_licenses_raw"
    scratch.mkdir(parents=True, exist_ok=True)

    jobs = [(prof, "Y") for prof in BUSINESS_PROFESSIONS] + [(prof, "N") for prof in PERSON_PROFESSIONS]

    all_rows = []
    seen = set()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for profession, facility in jobs:
                kind = "business" if facility == "Y" else "person"
                rows = None
                for attempt in range(3):
                    page = browser.new_page(accept_downloads=True)
                    try:
                        print(f"fetching {profession} ({kind})...", file=sys.stderr)
                        dest = fetch_profession(page, profession, facility, scratch)
                        rows = parse_file(dest)
                        print(f"  {profession} ({kind}): {len(rows)} rows", file=sys.stderr)
                        break
                    except Exception as e:
                        print(f"  {profession} ({kind}): attempt {attempt + 1}/3 failed: {e}",
                              file=sys.stderr)
                    finally:
                        page.close()
                if rows is None:
                    raise RuntimeError(f"Failed to fetch {profession} ({kind}) after 3 attempts")
                for row in rows:
                    key = (row[0], row[3])  # (full_name, license_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    all_rows.append(row)
        finally:
            browser.close()

    if len(all_rows) < MIN_PLAUSIBLE_ROWS:
        print(f"REFUSING TO WRITE: only {len(all_rows)} rows total, below the "
              f"{MIN_PLAUSIBLE_ROWS} floor — leaving any existing committed snapshot untouched.",
              file=sys.stderr)
        sys.exit(1)

    # No stable cursor exists for this source (a full Playwright scrape every run is the only
    # option — see db.replace_nj_licenses), so this always fully replaces the table rather than
    # upserting an incremental delta like the other three sources.
    conn = db.connect()
    db.replace_nj_licenses(conn, [dict(zip(FIELDS, row)) for row in all_rows])
    db.set_sync_state(conn, "nj_licenses", "full-replace", len(all_rows))
    conn.commit()
    conn.close()

    raw = json.dumps(all_rows, separators=(",", ":")).encode("utf-8")
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    compressed = compressor.compress(raw) + compressor.flush()
    with open("nj_licenses.json.deflate", "wb") as f:
        f.write(compressed)

    print(f"Wrote {len(all_rows)} rows ({len(raw)} bytes raw, {len(compressed)} bytes compressed) "
          f"to nj_licenses.json.deflate")


if __name__ == "__main__":
    main()
