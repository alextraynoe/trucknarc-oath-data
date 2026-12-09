#!/usr/bin/env python3
"""
Pulls NY State Department of State's "Active Corporations: Beginning 1800" dataset
(data.ny.gov, Socrata id 347w-7jig — ~829K active NY corporations/LLCs, domestic and
foreign-qualified) and writes a trimmed JSON snapshot, raw-deflate-compressed, to
ny_corporations.json.deflate — a second, independent local address source alongside
fmcsa_carriers.json.deflate.

Why a second source at all: FMCSA registration is only required for carriers running
interstate/heavy commercial vehicles — a huge share of NYC idling respondents (local
elevator/HVAC/fire-protection/flooring contractors with a single van) never register with
FMCSA at all, but ARE incorporated in NY. Tested against two weeks of Alex's real filings
before building this: of the FMCSA misses sampled, about half (Major Elevator, GWA
Mechanical, Presentation Products, ...) resolved immediately from this dataset.

Address preference: `location_address` (the entity's actual place of business) when present,
falling back to `dos_process_address` (the registered agent for service of process — often a
real address but sometimes a law firm or registered-agent-service mail drop, so it's a
fallback, not the first choice). CEO and registered-agent-name address fields are dropped
entirely — not useful for "where do we send this" and not worth the extra bytes.

Same validation discipline as fetch.py/fetch_fmcsa.py, after fetch.py's own silent-corruption
incidents: explicit HTTP status check (curl's exit code alone misses 4xx/5xx), confirm each
page actually parses to a list, and refuse to write/commit if the final count falls far short
of what's normal.
"""
import json
import zlib
import subprocess
import sys
import time

import db

ENDPOINT = "https://data.ny.gov/resource/347w-7jig.json"
PAGE_SIZE = 50000
FIELDS = [
    "dos_id", "current_entity_name",
    "location_address_1", "location_city", "location_state", "location_zip",
    "dos_process_address_1", "dos_process_city", "dos_process_state", "dos_process_zip",
]
# Measured 12/2026 at 829,172 — floor set well below that for legitimate future change, far
# above anything a partial/broken response could plausibly produce.
MIN_PLAUSIBLE_ROWS = 400_000


def fetch_page(offset: int, where: str) -> list:
    args = ["curl", "-s", "-m", "90", "-G", ENDPOINT, "-w", "\n%{http_code}",
            "--data-urlencode", f"$select={','.join(FIELDS)}",
            "--data-urlencode", "$order=dos_id",
            "--data-urlencode", f"$limit={PAGE_SIZE}",
            "--data-urlencode", f"$offset={offset}"]
    if where:
        args += ["--data-urlencode", f"$where={where}"]
    for attempt in range(3):
        out = subprocess.run(args, capture_output=True, timeout=100)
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
    conn = db.connect()
    cursor = db.get_cursor(conn, "ny_corporations")
    where = f"dos_id > '{cursor}'" if cursor else ""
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
        print(f"REFUSING TO WRITE: only {len(rows)} rows, below the {MIN_PLAUSIBLE_ROWS} floor — "
              f"leaving the existing committed snapshot untouched.", file=sys.stderr)
        sys.exit(1)

    if rows:
        db.upsert_ny_corporations(conn, rows)
        new_cursor = max(r["dos_id"] for r in rows if r.get("dos_id"))
        total = conn.execute("SELECT COUNT(*) FROM ny_corporations").fetchone()[0]
        db.set_sync_state(conn, "ny_corporations", new_cursor, total)
        conn.commit()
    conn.close()

    # Legacy JSON output, kept only until TruckNarcAI ships reading data.sqlite directly — see
    # fetch.py's identical comment. Only regenerated on the one-time full fetch.
    if is_full_fetch:
        # Positional arrays, not keyed objects — field names repeated 829K times would roughly
        # double the raw JSON for no benefit (same lesson as the Company Tiers snapshot). Order
        # matches FIELDS above; the app decodes by position.
        compact = [[row.get(f) for f in FIELDS] for row in rows]
        raw = json.dumps(compact, separators=(",", ":")).encode("utf-8")
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        compressed = compressor.compress(raw) + compressor.flush()
        with open("ny_corporations.json.deflate", "wb") as f:
            f.write(compressed)
        print(f"Wrote {len(rows)} rows ({len(raw)} bytes raw, {len(compressed)} bytes compressed) "
              f"to ny_corporations.json.deflate")
    else:
        print(f"Incremental run: {len(rows)} new row(s) upserted into data.sqlite "
              f"(ny_corporations.json.deflate left as-is)")


if __name__ == "__main__":
    main()
