#!/usr/bin/env python3
"""
Compresses data.sqlite -> data.sqlite.deflate (raw deflate, wbits=-15, no zlib/gzip header —
same convention as every *.json.deflate file in this repo: Apple's Compression framework decodes
raw deflate directly with no header-stripping code needed on the Swift side).

Streamed in chunks rather than compressing the whole file in one `zlib.compress(data)` call —
data.sqlite is 700MB+ and only going to grow (FMCSA alone is 2.25M rows); reading and compressing
it in one shot would hold the whole uncompressed file in the runner's memory for no reason when
streaming does the same job in bounded memory.
"""
import sys
import zlib

CHUNK = 4 * 1024 * 1024


def main():
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    with open("data.sqlite", "rb") as src, open("data.sqlite.deflate", "wb") as dst:
        total_in = 0
        while chunk := src.read(CHUNK):
            total_in += len(chunk)
            dst.write(compressor.compress(chunk))
        dst.write(compressor.flush())
    import os
    total_out = os.path.getsize("data.sqlite.deflate")
    print(f"Compressed data.sqlite ({total_in} bytes) to data.sqlite.deflate ({total_out} bytes)")


if __name__ == "__main__":
    main()
