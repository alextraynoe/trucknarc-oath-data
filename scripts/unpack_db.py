#!/usr/bin/env python3
"""
Decompresses <name>.sqlite.deflate -> <name>.sqlite (raw deflate, wbits=-15 — see pack_db.py).

Usage: python3 scripts/unpack_db.py oath   (or ny_corporations / nj_licenses)

Used at the start of each workflow run to recover the previous run's committed database before
this run's incremental fetches build on it; a missing .deflate file (first run ever for that
source) just means that source does its one-time full backfill, same as before this compression
step existed.
"""
import os
import sys
import zlib

CHUNK = 4 * 1024 * 1024


def main():
    name = sys.argv[1]
    src, dst = f"{name}.sqlite.deflate", f"{name}.sqlite"
    if not os.path.exists(src):
        print(f"{src} not found — {name} will do a full backfill this run")
        return
    decompressor = zlib.decompressobj(-15)
    with open(src, "rb") as f, open(dst, "wb") as out:
        while chunk := f.read(CHUNK):
            out.write(decompressor.decompress(chunk))
        out.write(decompressor.flush())
    print(f"Decompressed {src} to {dst} ({os.path.getsize(dst)} bytes)")


if __name__ == "__main__":
    main()
