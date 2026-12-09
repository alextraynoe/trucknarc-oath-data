#!/usr/bin/env python3
"""
Pulls ALL active FMCSA-registered carriers nationwide from the FMCSA Company Census File on
data.transportation.gov, and writes a trimmed JSON snapshot, raw-deflate-compressed, to
fmcsa_carriers.json.deflate — so a USDOT number or company-name lookup can be answered locally
instead of a live Socrata query every time, same reasoning as idling_violations.json.deflate.

Was scoped to NY/NJ/CT/PA only (285K rows) until 12/8/2026, when testing the 4-state version
against two weeks of Alex's real filings found it was silently missing big, extremely common
NYC respondents — FedEx, UPS, ABF Freight, Home Depot, Brinks, Budget Truck Rental — purely
because their legal address is out of state (Memphis, Atlanta, Fort Smith...), not because
they're unregistered. Going nationwide (~2.25M rows) fixes that at the cost of a much bigger
download; a company genuinely not in the snapshot yet still falls back to a live query
(`FMCSAClient.search`), same as before.

Positional arrays, not keyed objects (see FIELDS order below; the app decodes by position) —
field names repeated 2.25M times would nearly double the raw JSON for nothing. Same lesson
applied to `fetch_ny_corporations.py` and the Company Tiers snapshot before it.

Written from scratch with the validation `fetch.py` (the OATH idling-violations script) didn't
have until two of its own runs silently corrupted the live file: check the HTTP status
explicitly (curl's own exit code is 0 even for a 4xx/5xx — it only reports *transport*
failures), confirm each page is actually a list of rows (not a JSON error object, which is
exactly what corrupted idling_violations.json.deflate twice), and refuse to write/commit if the
final count falls far short of what's normal.
"""
import json
import os
import zlib
import subprocess
import sys
import time

# Outside the repo on purpose — this is resume state, not something to ever commit.
CHECKPOINT_PATH = "/private/tmp/claude-501/s/220790437983/scratchpad/fmcsa_fetch_checkpoint.jsonl"

ENDPOINT = "https://data.transportation.gov/resource/az4n-8mr2.json"
PAGE_SIZE = 50000
WHERE = "status_code='A'"
FIELDS = [
    "dot_number", "legal_name", "dba_name", "phy_street", "phy_city",
    "phy_state", "phy_zip", "phy_country", "status_code", "power_units",
]
# Measured 12/2026 at 2,249,654 nationwide — floor set well below that for legitimate future
# change, far above anything a partial/broken response could plausibly produce.
MIN_PLAUSIBLE_ROWS = 1_500_000


# Nationwide (2.25M rows, 45 pages) hits Socrata's flakiness far more than the old 4-state
# pull (6 pages) ever did — measured 12/8/2026: roughly 1 in 4 pages came back bad on the first
# try, and a 429 storm at the very last page (offset 2,200,000) outlasted 6 attempts topping
# out at 40s (~94s total) and killed the entire run with NOTHING salvaged, because at the time
# `main` held everything in memory with no checkpoint — despite this very comment already
# (wrongly) claiming resumability. Fixed for real: every successful page is appended to
# CHECKPOINT_PATH immediately, and a run that still dies after all retries leaves that
# checkpoint in place for the next invocation to resume from, instead of discarding ~45 minutes
# of work over one bad page.
RETRY_PAUSES = [2, 4, 8, 15, 25, 40, 60, 90]


def fetch_page(offset: int) -> list:
    for attempt, pause in enumerate(RETRY_PAUSES):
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
        print(f"  retry {attempt + 1}/{len(RETRY_PAUSES)} at offset {offset} (waiting {pause}s)", file=sys.stderr)
        time.sleep(pause)
    raise RuntimeError(f"Failed to fetch a valid page at offset {offset} after {len(RETRY_PAUSES)} attempts")


def load_checkpoint():
    rows = []
    if os.path.exists(CHECKPOINT_PATH):
        with open(CHECKPOINT_PATH) as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    return rows


def main():
    rows = load_checkpoint()
    offset = len(rows)  # Socrata's $offset need not align to a page boundary.
    if rows:
        print(f"resuming from checkpoint: {len(rows)} rows already in hand (offset {offset})",
              file=sys.stderr)

    with open(CHECKPOINT_PATH, "a") as cp_file:
        while True:
            page = fetch_page(offset)
            if not page:
                break
            # Positional arrays, not keyed objects — field names repeated 2.25M times would
            # nearly double the raw JSON for nothing (same lesson as ny_corporations and
            # Company Tiers).
            page_rows = [[row.get(f) for f in FIELDS] for row in page]
            for r in page_rows:
                cp_file.write(json.dumps(r) + "\n")
            cp_file.flush()
            rows.extend(page_rows)
            print(f"  fetched {len(rows)} rows so far...", file=sys.stderr)
            offset += len(page)
            if len(page) < PAGE_SIZE:
                break

    if len(rows) < MIN_PLAUSIBLE_ROWS:
        print(f"REFUSING TO WRITE: only {len(rows)} rows, below the {MIN_PLAUSIBLE_ROWS} floor — "
              f"leaving the existing committed snapshot untouched (checkpoint kept for next run).",
              file=sys.stderr)
        sys.exit(1)

    raw = json.dumps(rows, separators=(",", ":")).encode("utf-8")
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    compressed = compressor.compress(raw) + compressor.flush()
    with open("fmcsa_carriers.json.deflate", "wb") as f:
        f.write(compressed)

    os.remove(CHECKPOINT_PATH)  # done — don't resume into a stale checkpoint on the next run

    print(f"Wrote {len(rows)} rows ({len(raw)} bytes raw, {len(compressed)} bytes compressed) "
          f"to fmcsa_carriers.json.deflate")


if __name__ == "__main__":
    main()
