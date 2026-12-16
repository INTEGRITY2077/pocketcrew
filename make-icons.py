#!/usr/bin/env python3
"""Generate PocketCrew PWA icons (stdlib only, no binary assets in git)."""
import struct, zlib

def png(size, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))

import os
for size, path in ((192, "icon-192.png"), (512, "icon-512.png"),
                   (192, "android/res/mipmap-xxhdpi/ic_launcher.png"),
                   (512, "android/res/mipmap-xxxhdpi/ic_launcher.png")):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    open(path, "wb").write(png(size, (37, 99, 235)))
print("icons written")
