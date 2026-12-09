#!/usr/bin/env python3
"""
Compresses <name>.sqlite -> <name>.sqlite.deflate (raw deflate, wbits=-15, no zlib/gzip header —
same convention as every *.json.deflate file in this repo: Apple's Compression framework decodes
raw deflate directly with no header-stripping code needed on the Swift side).

Usage: python3 scripts/pack_db.py oath   (or ny_corporations / nj_licenses)

Streamed in chunks rather than compressing the whole file in one `zlib.compress(data)` call, for
bounded memory regardless of how large any one of these ever grows.
"""
import os
import sys
import zlib

CHUNK = 4 * 1024 * 1024


def main():
    name = sys.argv[1]
    src, dst = f"{name}.sqlite", f"{name}.sqlite.deflate"
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    with open(src, "rb") as f, open(dst, "wb") as out:
        total_in = 0
        while chunk := f.read(CHUNK):
            total_in += len(chunk)
            out.write(compressor.compress(chunk))
        out.write(compressor.flush())
    print(f"Compressed {src} ({total_in} bytes) to {dst} ({os.path.getsize(dst)} bytes)")


if __name__ == "__main__":
    main()
