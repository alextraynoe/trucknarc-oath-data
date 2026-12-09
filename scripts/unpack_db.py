#!/usr/bin/env python3
"""
Decompresses data.sqlite.deflate -> data.sqlite (raw deflate, wbits=-15 — see pack_db.py).
Streamed in chunks for the same reason pack_db.py streams on the way in. Used at the start of
each workflow run to recover the previous run's database before this run's incremental fetches
build on it; a missing/absent .deflate file (first run ever) just means every source does its
one-time full backfill, same as before this compression step existed.
"""
import sys
import zlib

CHUNK = 4 * 1024 * 1024


def main():
    decompressor = zlib.decompressobj(-15)
    with open("data.sqlite.deflate", "rb") as src, open("data.sqlite", "wb") as dst:
        while chunk := src.read(CHUNK):
            dst.write(decompressor.decompress(chunk))
        dst.write(decompressor.flush())
    import os
    print(f"Decompressed data.sqlite.deflate to data.sqlite ({os.path.getsize('data.sqlite')} bytes)")


if __name__ == "__main__":
    main()
