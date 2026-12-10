#!/usr/bin/env python3
"""
One-time (re-runnable) job: resolve a real address for the top 10,000 most-frequently-cited
OATH idling respondents citywide (54.3%/56.7%/81.7% of all tickets are covered by the top
50/1,000/10,000 respectively — a sharp power-law). Not part of the daily refresh pipeline
(scripts/) — this is a bounded, one-time enrichment, run by hand and committed as a small extra
file (top_companies.sqlite), so TruckNarcAI never has to make a live FMCSA/NY-corp/NJ lookup for
any of these 10,000 names at all.

Resolution order per company, cheapest first:
  1. ny_corporations.sqlite (local, free, instant)
  2. nj_licenses.sqlite (local, free, instant)
  3. Live FMCSA query (data.transportation.gov) — zip-narrowed first (using the respondent's own
     most-common OATH zip), falling back to name-only. Only reached for companies not in 1/2.

Resumable: writes to tools/cache/top_companies.jsonl incrementally, keyed by normalized name —
re-running skips anything already resolved (or already confirmed unresolvable) from a prior run.
"""
import concurrent.futures
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import db

CACHE_PATH = Path(__file__).resolve().parent / "cache" / "top_companies.jsonl"
MERGES_PATH = Path(__file__).resolve().parent / "cache" / "company_merges.json"
FMCSA_ENDPOINT = "https://data.transportation.gov/resource/az4n-8mr2.json"
TOP_N = 20_000


def load_merges() -> dict[str, str]:
    """variant_key -> canonical_key, from dedup_companies.py. Missing file just means no merges
    (e.g. before that script was ever run) — not an error."""
    return json.load(open(MERGES_PATH)) if MERGES_PATH.exists() else {}


def top_companies(conn) -> tuple[list[tuple[str, str, str, int]], dict[str, str]]:
    """(name_normalized, most_common_display_name, most_common_zip, ticket_count), by volume —
    plus the variant->canonical map actually used, so callers can check the cache under a
    variant's OWN key too (reuses a lookup already done before this merge map existed, instead
    of re-querying FMCSA for a company that's already resolved under a different spelling)."""
    merges = load_merges()
    rows = conn.execute("""
        SELECT respondent_last_name, respondent_address_zip_code FROM oath_idling
        WHERE respondent_last_name IS NOT NULL AND respondent_last_name != ''
    """).fetchall()
    groups: dict[str, dict] = defaultdict(lambda: {"count": 0, "names": Counter(), "zips": Counter(), "variants": set()})
    for name, zip_ in rows:
        key = db.normalize_respondent(name)
        if not key:
            continue
        canon = merges.get(key, key)
        g = groups[canon]
        g["count"] += 1
        g["names"][name] += 1
        g["variants"].add(key)
        if zip_:
            g["zips"][zip_] += 1
    ranked = sorted(groups.items(), key=lambda kv: -kv[1]["count"])[:TOP_N]
    result = [
        (key, g["names"].most_common(1)[0][0], g["zips"].most_common(1)[0][0] if g["zips"] else "", g["count"])
        for key, g in ranked
    ]
    variants_by_canon = {key: g["variants"] for key, g in ranked}
    return result, variants_by_canon


def fmcsa_query(where: str) -> list[dict]:
    args = ["curl", "-s", "-m", "20", "-G", FMCSA_ENDPOINT, "-w", "\n%{http_code}",
            "--data-urlencode", f"$where={where}",
            "--data-urlencode", "$order=power_units DESC",
            "--data-urlencode", "$limit=3"]
    for attempt in range(2):
        out = subprocess.run(args, capture_output=True, timeout=30)
        if out.returncode == 0 and out.stdout:
            text = out.stdout.decode("utf-8", errors="replace")
            body, _, status = text.rpartition("\n")
            if status.strip() == "200":
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, list):
                        return parsed
                except json.JSONDecodeError:
                    pass
    return []


def name_clause(display_name: str) -> str | None:
    cleaned = re.sub(r"[^A-Z0-9 ]", "", display_name.upper()).strip()
    cleaned = " ".join(cleaned.split())
    if len(cleaned) < 4:
        return None
    fragment = cleaned[:28]
    return f"upper(legal_name) like '%{fragment}%' OR upper(dba_name) like '%{fragment}%'"


def resolve_fmcsa(display_name: str, zip_code: str) -> dict | None:
    clause = name_clause(display_name)
    if clause is None:
        return None
    if zip_code:
        rows = fmcsa_query(f"status_code='A' AND phy_zip='{zip_code}' AND ({clause})")
        if rows:
            return {**rows[0], "_matched_by": f"zip {zip_code}"}
    rows = fmcsa_query(f"status_code='A' AND ({clause})")
    if rows:
        return {**rows[0], "_matched_by": "name"}
    return None


def load_cache() -> dict[str, dict]:
    cache = {}
    if CACHE_PATH.exists():
        with open(CACHE_PATH) as f:
            for line in f:
                rec = json.loads(line)
                cache[rec["key"]] = rec
    return cache


def main():
    CACHE_PATH.parent.mkdir(exist_ok=True)
    conn = db.connect("oath")
    companies, variants_by_canon = top_companies(conn)
    print(f"Resolving addresses for top {len(companies)} companies "
          f"({sum(c for *_, c in companies)} tickets, "
          f"{100 * sum(c for *_, c in companies) / conn.execute('SELECT COUNT(*) FROM oath_idling').fetchone()[0]:.1f}% of all OATH idling tickets)")

    nycorp = db.sqlite3.connect(db.DB_PATHS["ny_corporations"])
    njlic = db.sqlite3.connect(db.DB_PATHS["nj_licenses"])

    cache = load_cache()
    cache_file = open(CACHE_PATH, "a")

    need_live = []
    resolved_local = 0
    reused_from_variant = 0
    for key, display, zip_, count in companies:
        if key in cache:
            continue
        # A variant spelling merged into this canonical key may already have been resolved
        # under its OWN key in an earlier run (before company_merges.json existed, or before
        # this group got merged) — reuse that instead of re-querying FMCSA for the same company.
        reused = next((cache[v] for v in variants_by_canon.get(key, ()) if v in cache and cache[v].get("source")), None)
        if reused:
            rec = {**reused, "key": key, "display": display, "count": count}
            cache_file.write(json.dumps(rec) + "\n"); cache_file.flush()
            cache[key] = rec
            reused_from_variant += 1
            continue
        ny = nycorp.execute("SELECT current_entity_name, location_address_1, location_city, location_state, "
                             "location_zip, dos_process_address_1, dos_process_city, dos_process_state, dos_process_zip "
                             "FROM ny_corporations WHERE name_normalized = ? LIMIT 1", (key,)).fetchone()
        if ny:
            rec = {"key": key, "display": display, "count": count, "source": "ny_corporations",
                   "name": ny[0], "address1": ny[1] or ny[5], "city": ny[2] or ny[6],
                   "state": ny[3] or ny[7], "zip": ny[4] or ny[8]}
            cache_file.write(json.dumps(rec) + "\n"); cache_file.flush()
            resolved_local += 1
            continue
        nj = njlic.execute("SELECT full_name, addr_line_1, addr_line_2, addr_city, addr_state, addr_zipcode "
                            "FROM nj_licenses WHERE name_normalized = ? LIMIT 1", (key,)).fetchone()
        if nj:
            rec = {"key": key, "display": display, "count": count, "source": "nj_licenses",
                   "name": nj[0], "address1": nj[1], "address2": nj[2], "city": nj[3],
                   "state": nj[4], "zip": nj[5]}
            cache_file.write(json.dumps(rec) + "\n"); cache_file.flush()
            resolved_local += 1
            continue
        need_live.append((key, display, zip_, count))

    print(f"resolved locally this run: {resolved_local}; reused from a merged variant's cache: {reused_from_variant}; "
          f"already cached: {len(cache)}; need live FMCSA: {len(need_live)}")

    def work(item):
        key, display, zip_, count = item
        row = resolve_fmcsa(display, zip_)
        if row:
            return {"key": key, "display": display, "count": count, "source": "fmcsa",
                     "name": row.get("legal_name") or row.get("dba_name") or display,
                     "address1": row.get("phy_street"), "city": row.get("phy_city"),
                     "state": row.get("phy_state"), "zip": row.get("phy_zip"),
                     "usdot": row.get("dot_number"), "matched_by": row.get("_matched_by")}
        return {"key": key, "display": display, "count": count, "source": None}

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for rec in pool.map(work, need_live):
            cache_file.write(json.dumps(rec) + "\n"); cache_file.flush()
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{len(need_live)} live lookups done...", file=sys.stderr)

    cache_file.close()
    print("Done.")


if __name__ == "__main__":
    main()
