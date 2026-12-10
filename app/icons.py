"""Pure-Python PNG and ICO asset generator (zero Pillow dependency)."""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

from app.config import ICON_ICO_PATH, ICON_PNG_PATH, ensure_dirs


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)


def _render_badge_rgba(size: int = 32) -> bytes:
    """Render a crisp circular emerald live-score badge with white goal/pulse ring."""
    rows: list[bytes] = []
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    radius = size * 0.46

    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            dx = x - cx
            dy = y - cy
            dist = math.hypot(dx, dy)

            if dist > radius + 0.8:
                row.extend((0, 0, 0, 0))
                continue

            # Anti-aliased outer edge
            alpha = 255
            if dist > radius - 0.5:
                alpha = max(0, min(255, int((radius + 0.8 - dist) / 1.3 * 255)))

            # Emerald gradient background (#10b981 -> #065f46)
            t = (x + y) / (2.0 * size)
            r = int(16 * (1 - t) + 6 * t)
            g = int(185 * (1 - t) + 115 * t)
            b = int(129 * (1 - t) + 80 * t)

            # White inner ring + center dot (stylized pitch / live beacon)
            ring_r = size * 0.27
            ring_dist = abs(dist - ring_r)
            if ring_dist < size * 0.055 or dist < size * 0.11:
                r, g, b = 255, 255, 255
            elif abs(dy) < size * 0.032 and dist < radius * 0.82:
                r, g, b = 220, 252, 231

            row.extend((r, g, b, alpha))
        rows.append(bytes(row))

    return b"".join(rows)


def _build_png(size: int = 64) -> bytes:
    raw = _render_badge_rgba(size)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    idat = zlib.compress(raw, level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _build_ico_from_pngs(sizes: tuple[int, ...] = (16, 32, 48)) -> bytes:
    images = [(s, _build_png(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = []
    payloads = []
    for size, png_bytes in images:
        dim = 0 if size >= 256 else size
        entries.append(
            struct.pack(
                "<BBBBHHII",
                dim,
                dim,
                0,
                0,
                1,
                32,
                len(png_bytes),
                offset,
            )
        )
        payloads.append(png_bytes)
        offset += len(png_bytes)
    return header + b"".join(entries) + b"".join(payloads)


def ensure_icons() -> tuple[Path, Path]:
    """Generate app.png and app.ico if they do not exist yet."""
    ensure_dirs()
    if not ICON_PNG_PATH.exists():
        ICON_PNG_PATH.write_bytes(_build_png(128))
    if not ICON_ICO_PATH.exists():
        ICON_ICO_PATH.write_bytes(_build_ico_from_pngs((16, 32, 48)))
    return ICON_ICO_PATH, ICON_PNG_PATH
