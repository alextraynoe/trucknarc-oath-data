#!/usr/bin/env python3
"""
Pulls every DEP idling-charge row from NYC's OATH Hearings Division Case Status dataset
(jz4z-kudi on data.cityofnewyork.us) and writes a trimmed JSON snapshot, raw-deflate-compressed,
to idling_violations.json.deflate.

Raw deflate (zlib.compressobj with wbits=-15), not .gz: Apple's Compression framework decodes
raw deflate directly (`(data as NSData).decompressed(using: .zlib)`) with no header-stripping
code needed on the Swift side. A real gzip file has an extra 10-byte header + 8-byte trailer
that framework doesn't understand, so producing actual gzip here would just mean writing that
parsing by hand in Swift for no benefit.

Why this filter: a complaint only counts as a "prior" under 15 RCNY 43-01(5) if it's a DEP
§24-163 idling finding. Pulling just that subset (instead of the full ~2.9M-row OATH dataset)
keeps this small enough to host as a plain file, no Git LFS needed.

Why these fields: everything TruckNarcAI's PriorOffense/CompanyDirectory lookups actually use.
Notably respondent_address_house/borough/zip_code are the ONLY address fields NYC publishes for
the respondent — no street, city, or state. That's a known gap; the app fills it in with a
one-off Claude+web-search lookup only when a company isn't already in Alex's own curated lists
and FMCSA can't find it either (see CompanyDirectory.swift).

Found 12/8/2026: this script had NO validation anywhere in its pipeline. Socrata (NYC Open
Data's platform) occasionally answers even a well-formed request with a JSON *object*
(`{"message": ..., "errorCode": ..., "data": ...}`) instead of the expected array of rows —
sometimes over plain HTTP 200, sometimes a non-200 that curl's `-s` flag (no `-f`) doesn't
surface as a failure at all, since curl itself still "succeeded" at making the request. Neither
case was ever checked for:
  - `fetch_page` accepted ANY valid JSON as a page, never checking it was actually a *list*.
  - The retry loop keyed off curl's own exit code, which is 0 even for a non-200 HTTP response —
    so an HTTP error from Socrata never even triggered a retry.
  - `main()`'s `rows.extend(page)` on a *dict* page silently iterates its three string KEYS as if
    they were three real ticket rows (Python's normal dict-iteration behavior) instead of raising.
  - Nothing checked the final row count was remotely plausible before writing and committing.
The result: at least two broken pushes landed in the live repo before anyone noticed — Dec 6
wrote a 3.3M-row-short partial file after an early page failed silently, and Dec 8 wrote a
29-byte file containing literally the three strings "message"/"errorCode"/"data" as its only
"rows", after the very first page got an error object back. Every phone that downloaded either
of those got corrupted or empty prior-offense data with no visible explanation beyond a generic
decode failure. Fixed with HTTP-status checking, page-shape validation, and a final floor on the
total row count below which the whole run fails loudly (non-zero exit, no commit) instead of
quietly overwriting good data with bad.
"""
import json
import zlib
import subprocess
import sys
import time

import db

ENDPOINT = "https://data.cityofnewyork.us/resource/jz4z-kudi.json"
PAGE_SIZE = 50000
# The real count has been ~365K-372K every successful run since this was built (11/25/2026).
# Floor set well below that — comfortable margin for genuine future growth/shrinkage in NYC's
# own data — but far above what any partial/broken response could plausibly produce.
MIN_PLAUSIBLE_ROWS = 300_000

FIELDS = [
    "ticket_number", "violation_date", "issuing_agency",
    "respondent_last_name", "respondent_address_house",
    "respondent_address_borough", "respondent_address_zip_code",
    "hearing_status", "hearing_result", "violation_details",
    "charge_1_code_section", "charge_1_code_description",
    "charge_2_code_section", "charge_2_code_description",
    "charge_3_code_section", "charge_3_code_description",
    "charge_4_code_section", "charge_4_code_description",
]

# Idling can land on any of the 4 charge slots, not just the first — matches OATHClient.swift's
# own live-query WHERE clause so the snapshot and the (still-available) live fallback agree.
WHERE = "issuing_agency like 'DEP%' AND (" + " OR ".join(
    f"charge_{n}_code_section like '24-163%' OR upper(charge_{n}_code_description) like '%IDLING%'"
    for n in (1, 2, 3, 4)
) + ")"


def fetch_page(offset: int, where: str) -> list:
    # curl, not urllib — this project's own CLAUDE.md notes urllib's SSL verification fails
    # under isolated/sandboxed Python; curl sidesteps it cleanly. `-w "\n%{http_code}"` appends
    # the status code as a trailing line, since curl's own exit code stays 0 even for a 4xx/5xx
    # HTTP response (curl only reports *transport*-level failures, not HTTP-level ones) — without
    # reading this, a Socrata error response looked identical to success.
    for attempt in range(3):
        out = subprocess.run(["curl", "-s", "-m", "60", "-G", ENDPOINT, "-w", "\n%{http_code}",
                               "--data-urlencode", f"$select={','.join(FIELDS)}",
                               "--data-urlencode", f"$where={where}",
                               "--data-urlencode", "$order=ticket_number",
                               "--data-urlencode", f"$limit={PAGE_SIZE}",
                               "--data-urlencode", f"$offset={offset}"],
                              capture_output=True, timeout=70)
        if out.returncode == 0 and out.stdout:
            text = out.stdout.decode("utf-8", errors="replace")
            body, _, status = text.rpartition("\n")
            if status.strip() == "200":
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = None
                # The one check that was missing entirely: a page must be a LIST of row objects.
                # Socrata's own error shape is a JSON *object* (message/errorCode/data) — valid
                # JSON, wrong shape — and silently accepting it here is exactly what corrupted the
                # last two runs.
                if isinstance(parsed, list):
                    return parsed
                print(f"  offset {offset}: got a 200 but the body wasn't a row list "
                      f"({type(parsed).__name__}) — {body[:200]!r}", file=sys.stderr)
            else:
                print(f"  offset {offset}: HTTP {status.strip() or '?'} — {body[:200]!r}", file=sys.stderr)
        print(f"  retry {attempt + 1} at offset {offset}", file=sys.stderr)
        time.sleep(2)
    raise RuntimeError(f"Failed to fetch a valid page at offset {offset} after 3 attempts")


def main():
    conn = db.connect()
    cursor = db.get_cursor(conn, "oath_idling")
    # First run ever (no cursor yet) does the full historical pull, same as before; every run
    # after only asks Socrata for rows past the last one we've already ingested — see db.py's
    # module docstring for why `ticket_number` (already the `$order` column here) is a safe,
    # monotonically-assigned cursor for this dataset.
    where = WHERE + (f" AND ticket_number > '{cursor}'" if cursor else "")
    is_full_fetch = cursor is None

    rows = []
    offset = 0
    while True:
        page = fetch_page(offset, where)
        if not page:
            break
        rows.extend(page)
        print(f"  fetched {len(rows)} rows so far...", file=sys.stderr)
        offset += PAGE_SIZE
        if len(page) < PAGE_SIZE:
            break

    if is_full_fetch and len(rows) < MIN_PLAUSIBLE_ROWS:
        # Fail loudly instead of writing/committing — a short run here used to silently overwrite
        # a good snapshot with a broken one, breaking prior-offense lookups on every phone with no
        # visible cause until someone actually noticed the feature wasn't working. Only applies to
        # the one-time full fetch — a normal incremental run legitimately returns a small number
        # of new rows, sometimes zero.
        print(f"REFUSING TO WRITE: only {len(rows)} rows, below the {MIN_PLAUSIBLE_ROWS} floor — "
              f"this run almost certainly hit a Socrata error partway through. Leaving the "
              f"existing committed snapshot untouched.", file=sys.stderr)
        sys.exit(1)

    if rows:
        db.upsert_oath(conn, rows)
        new_cursor = max(r["ticket_number"] for r in rows if r.get("ticket_number"))
        total = conn.execute("SELECT COUNT(*) FROM oath_idling").fetchone()[0]
        db.set_sync_state(conn, "oath_idling", new_cursor, total)
        conn.commit()
    conn.close()

    # Legacy JSON output, kept only until TruckNarcAI ships reading data.sqlite directly — once
    # it does, delete this block (and the import json/zlib at the top) rather than keep
    # maintaining two copies of the same data. Only regenerated on the one-time full fetch — an
    # incremental run's `rows` is just the day's delta, not the whole dataset, so rewriting the
    # legacy file from it would corrupt it the exact way the validation above exists to prevent.
    if is_full_fetch:
        raw = json.dumps(rows, separators=(",", ":")).encode("utf-8")
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        compressed = compressor.compress(raw) + compressor.flush()
        with open("idling_violations.json.deflate", "wb") as f:
            f.write(compressed)
        print(f"Wrote {len(rows)} rows ({len(raw)} bytes raw, {len(compressed)} bytes compressed) "
              f"to idling_violations.json.deflate")
    else:
        print(f"Incremental run: {len(rows)} new/changed row(s) upserted into data.sqlite "
              f"(idling_violations.json.deflate left as-is)")


if __name__ == "__main__":
    main()
