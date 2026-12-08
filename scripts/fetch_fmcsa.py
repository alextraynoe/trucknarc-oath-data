#!/usr/bin/env python3
"""
Pulls active FMCSA-registered carriers near NYC (NY/NJ/CT/PA — the same "plausible nearby
states" TruckNarcAI already uses to flag a suspicious name-only match) from the FMCSA Company
Census File on data.transportation.gov, and writes a trimmed JSON snapshot, raw-deflate-
compressed, to fmcsa_carriers.json.deflate — so a USDOT number or company-name lookup can be
answered locally instead of a live Socrata query every time, same reasoning as
idling_violations.json.deflate.

Scoped to NY/NJ/CT/PA, not all ~2.25M active US carriers (that's the whole national census —
~66MB raw before compression, and almost entirely irrelevant to NYC idling complaints): 285K
rows covers the overwhelming majority of real matches. A company genuinely registered further
away still works — `FMCSAClient.search` falls back to a live query when the local snapshot has
nothing — this just makes the common case instant and free instead of a network round trip.

Written from scratch with the validation `fetch.py` (the OATH idling-violations script) didn't
have until two of its own runs silently corrupted the live file: check the HTTP status
explicitly (curl's own exit code is 0 even for a 4xx/5xx — it only reports *transport*
failures), confirm each page is actually a list of rows (not a JSON error object, which is
exactly what corrupted idling_violations.json.deflate twice), and refuse to write/commit if the
final count falls far short of what's normal.
"""
import json
import zlib
import subprocess
import sys
import time

ENDPOINT = "https://data.transportation.gov/resource/az4n-8mr2.json"
PAGE_SIZE = 50000
WHERE = "status_code='A' AND phy_state in('NY','NJ','CT','PA')"
FIELDS = [
    "dot_number", "legal_name", "dba_name", "phy_street", "phy_city",
    "phy_state", "phy_zip", "phy_country", "status_code", "power_units",
]
# Measured 12/2026 at 285,187 — floor set well below that for legitimate future change, far
# above anything a partial/broken response could plausibly produce.
MIN_PLAUSIBLE_ROWS = 150_000


def fetch_page(offset: int) -> list:
    for attempt in range(3):
        out = subprocess.run(["curl", "-s", "-m", "60", "-G", ENDPOINT, "-w", "\n%{http_code}",
                               "--data-urlencode", f"$select={','.join(FIELDS)}",
                               "--data-urlencode", f"$where={WHERE}",
                               "--data-urlencode", "$order=dot_number",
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
    rows = []
    offset = 0
    while True:
        page = fetch_page(offset)
        if not page:
            break
        rows.extend(page)
        print(f"  fetched {len(rows)} rows so far...", file=sys.stderr)
        offset += PAGE_SIZE
        if len(page) < PAGE_SIZE:
            break

    if len(rows) < MIN_PLAUSIBLE_ROWS:
        print(f"REFUSING TO WRITE: only {len(rows)} rows, below the {MIN_PLAUSIBLE_ROWS} floor — "
              f"leaving the existing committed snapshot untouched.", file=sys.stderr)
        sys.exit(1)

    raw = json.dumps(rows, separators=(",", ":")).encode("utf-8")
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    compressed = compressor.compress(raw) + compressor.flush()
    with open("fmcsa_carriers.json.deflate", "wb") as f:
        f.write(compressed)

    print(f"Wrote {len(rows)} rows ({len(raw)} bytes raw, {len(compressed)} bytes compressed) "
          f"to fmcsa_carriers.json.deflate")


if __name__ == "__main__":
    main()
