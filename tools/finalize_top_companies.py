#!/usr/bin/env python3
"""
Builds the final top_companies.sqlite from tools/cache/top_companies.jsonl (written by
build_top_companies.py). Only keeps rows that actually resolved to a real address — a company
build_top_companies.py couldn't resolve anywhere just isn't in the file, same graceful-nothing
as any other lookup tier on-device.

Shipped as a BUNDLED APP RESOURCE (Xcode copies it into the app binary), not downloaded — it's
small enough (well under 2MB) that there's no reason to compress it or fetch it over the network
at all; see TruckNarcAI/Services/TopCompaniesSnapshotService.swift.
"""
import json
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = REPO_ROOT / "tools" / "cache" / "top_companies.jsonl"
OUT_PATH = REPO_ROOT / "top_companies.sqlite"


def main():
    rows = {}
    with open(CACHE_PATH) as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("source") and (rec.get("address1") or "").strip():
                rows[rec["key"]] = rec

    print(f"{len(rows)} of the cached entries have a real resolved address")

    if OUT_PATH.exists():
        OUT_PATH.unlink()
    conn = sqlite3.connect(OUT_PATH)
    conn.executescript("""
        CREATE TABLE top_companies (
            name_normalized TEXT PRIMARY KEY,
            display_name TEXT,
            source TEXT,
            address1 TEXT,
            address2 TEXT,
            city TEXT,
            state TEXT,
            zip TEXT,
            usdot TEXT,
            ticket_count INTEGER
        );
        CREATE INDEX idx_top_companies_name ON top_companies(name_normalized);
        CREATE INDEX idx_top_companies_usdot ON top_companies(usdot);
    """)
    for key, r in rows.items():
        conn.execute(
            "INSERT INTO top_companies (name_normalized, display_name, source, address1, address2, "
            "city, state, zip, usdot, ticket_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, r.get("name") or r.get("display"), r.get("source"), r.get("address1"), r.get("address2"),
             r.get("city"), r.get("state"), r.get("zip"), r.get("usdot"), r.get("count")),
        )
    conn.commit()
    by_source = {}
    for r in rows.values():
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    print("by source:", by_source)
    print("file size:", OUT_PATH.stat().st_size, "bytes")
    conn.close()


if __name__ == "__main__":
    main()
