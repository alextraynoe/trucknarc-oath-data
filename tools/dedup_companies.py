#!/usr/bin/env python3
"""
Merges near-duplicate company names in oath_idling's respondent_last_name before ranking for
build_top_companies.py — e.g. "BRINKS INCORPORATED" (1,987 tickets) and "BRINK'S INCORPORATED"
(1,253 tickets) are the same company but `normalize_respondent` alone doesn't catch the apostrophe
difference once it's stripped of letters-only comparison... actually it strips punctuation, so the
real splitters here are things like missing spaces, truncated suffixes, and genuine misspellings.
Ported down to a bounded version of the sibling trucknarc web-dashboard project's company-name
dedup (`ctCluster`), which solved the identical problem against the identical dataset and validated
it (3,706 -> 3,378 real companies). Pure, CPU-only, no network — safe to run alongside the live
FMCSA resolution job.

Clustering rule (same shape as ctCluster, simplified):
  - Same first 3 characters (bucketing, keeps this out of O(n^2) territory).
  - Keys >= 10 chars: merge if edit distance <= 1 (<=2 if both >= 20 chars).
  - A shorter key (>= 7 chars) that's an exact prefix of a longer one merges into it, but only
    when exactly ONE longer key in the bucket has it as a prefix — an ambiguous prefix (two
    unrelated longer companies sharing a short front part) is left alone.
  - Never merges two keys that already each have >= 500 tickets on their own (both well-
    established, independently spelled — a coincidental 1-edit collision between two real
    different companies, not a typo) unless they're an exact digit-for-digit match otherwise.

Union-find merges transitively. Output: cache/company_merges.json, {variant_key: canonical_key}.
"""
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import db

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "tools" / "cache" / "company_merges.json"

AMBIGUOUS_FLOOR = 500  # tickets; see docstring


def edit_distance_le(a: str, b: str, max_dist: int) -> bool:
    """Early-exits once it's clear the distance exceeds max_dist — these strings are short
    (company names), so a plain DP table is fine; the early exit matters because this runs over
    many candidate pairs."""
    if abs(len(a) - len(b)) > max_dist:
        return False
    if a == b:
        return True
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = cur[0]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            row_min = min(row_min, cur[j])
        if row_min > max_dist:
            return False
        prev = cur
    return prev[len(b)] <= max_dist


def main():
    conn = sqlite3.connect(db.DB_PATHS["oath"])
    rows = conn.execute("""
        SELECT respondent_last_name, COUNT(*) c FROM oath_idling
        WHERE respondent_last_name IS NOT NULL AND respondent_last_name != ''
        GROUP BY respondent_last_name
    """).fetchall()

    counts: dict[str, int] = defaultdict(int)
    for name, c in rows:
        key = db.normalize_respondent(name)
        if key:
            counts[key] += c

    keys = sorted(counts.keys(), key=lambda k: -counts[k])
    buckets: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        if len(k) >= 3:
            buckets[k[:3]].append(k)

    parent: dict[str, str] = {k: k for k in keys}

    def find(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        # Heavier key (more tickets) stays canonical — matches the sibling project's rule.
        if counts[ra] < counts[rb]:
            ra, rb = rb, ra
        parent[rb] = ra

    merges_found = 0
    for bucket_keys in buckets.values():
        if len(bucket_keys) < 2:
            continue
        for i, a in enumerate(bucket_keys):
            for b in bucket_keys[i + 1:]:
                if find(a) == find(b):
                    continue
                both_established = counts[a] >= AMBIGUOUS_FLOOR and counts[b] >= AMBIGUOUS_FLOOR
                merge = False
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(shorter) >= 7 and longer.startswith(shorter):
                    # Ambiguous-prefix guard: only merge if `shorter` is a prefix of exactly one
                    # other key in this bucket.
                    prefix_matches = [k for k in bucket_keys if k != shorter and k.startswith(shorter)]
                    if len(prefix_matches) == 1 and not both_established:
                        merge = True
                elif len(a) >= 10 and len(b) >= 10:
                    max_dist = 2 if (len(a) >= 20 and len(b) >= 20) else 1
                    if edit_distance_le(a, b, max_dist) and not both_established:
                        merge = True
                if merge:
                    union(a, b)
                    merges_found += 1

    out = {}
    for k in keys:
        canon = find(k)
        if canon != k:
            out[k] = canon

    OUT_PATH.parent.mkdir(exist_ok=True)
    json.dump(out, open(OUT_PATH, "w"), indent=0)
    print(f"{len(keys)} distinct normalized companies -> {len(set(find(k) for k in keys))} after merging")
    print(f"{len(out)} variant keys merged into a canonical name ({merges_found} pairwise merges found)")
    print("\nsample merges:")
    for variant, canon in list(out.items())[:20]:
        print(f"  {variant!r} -> {canon!r}  ({counts[variant]} + {counts[canon]} tickets)")


if __name__ == "__main__":
    main()
