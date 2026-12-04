"""NodeHop's logo, drawn in pure Python (no image library): a baton hopping from one node to another.

`write_png(path, size)` renders it; `ensure_icons()` caches a PNG (Linux
notifications) and, on macOS, an .icns built with the system's sips/iconutil.
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Callable, List, Tuple

from nodehop.config import home_dir

Color = Tuple[float, float, float]

TOP: Color = (0.44, 0.33, 0.98)     # violet
BOTTOM: Color = (0.12, 0.62, 0.95)  # blue
WHITE: Color = (1.0, 1.0, 1.0)
GLOW: Color = (1.0, 0.82, 0.35)     # warm baton


def _clamp(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _round_rect(px: float, py: float, half: float, radius: float) -> float:
    qx, qy = abs(px) - half + radius, abs(py) - half + radius
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    return outside + min(max(qx, qy), 0.0) - radius


def _circle(px: float, py: float, cx: float, cy: float, r: float) -> float:
    return math.hypot(px - cx, py - cy) - r


def _arc(px: float, py: float, cx: float, cy: float, r: float, width: float, a0: float, a1: float) -> float:
    """Distance to a stroked arc between angles a0..a1 (radians, y up), with round caps."""
    ang = math.atan2(cy - py, px - cx)
    if a0 <= ang <= a1:
        return abs(math.hypot(px - cx, py - cy) - r) - width / 2
    ends = [(cx + r * math.cos(a), cy - r * math.sin(a)) for a in (a0, a1)]
    return min(math.hypot(px - ex, py - ey) for ex, ey in ends) - width / 2


def _triangle(px: float, py: float, pts: List[Tuple[float, float]]) -> float:
    """Signed distance to a triangle (negative inside)."""
    d = float("inf")
    sign = 1.0
    for i in range(3):
        (ax, ay), (bx, by) = pts[i], pts[(i + 1) % 3]
        ex, ey = bx - ax, by - ay
        wx, wy = px - ax, py - ay
        t = _clamp((wx * ex + wy * ey) / (ex * ex + ey * ey))
        d = min(d, math.hypot(wx - ex * t, wy - ey * t))
    (ax, ay), (bx, by), (cx, cy) = pts
    c1 = (bx - ax) * (py - ay) - (by - ay) * (px - ax)
    c2 = (cx - bx) * (py - by) - (cy - by) * (px - bx)
    c3 = (ax - cx) * (py - cy) - (ay - cy) * (px - cx)
    if (c1 >= 0 and c2 >= 0 and c3 >= 0) or (c1 <= 0 and c2 <= 0 and c3 <= 0):
        sign = -1.0
    return sign * d


def render(size: int) -> List[List[Tuple[int, int, int, int]]]:
    s = size / 100.0  # design on a 100x100 grid
    aa = 1.0 / s      # one pixel, in grid units, for anti-aliasing

    def cover(dist: float) -> float:
        return _clamp(0.5 - dist / aa)

    angle_tip = math.radians(34)
    cx, cy, r = 50.0, 66.0, 25.0
    tip = (cx + r * math.cos(angle_tip), cy - r * math.sin(angle_tip))
    # Arrowhead along the arc's tangent at its end.
    tx, ty = math.sin(angle_tip), math.cos(angle_tip)  # direction of travel (clockwise, y down)
    nx, ny = -ty, tx
    head = [
        (tip[0] + tx * 8.5, tip[1] + ty * 8.5),
        (tip[0] - nx * 6.5 - tx * 1.0, tip[1] - ny * 6.5 - ty * 1.0),
        (tip[0] + nx * 6.5 - tx * 1.0, tip[1] + ny * 6.5 - ty * 1.0),
    ]
    shapes: List[Tuple[Callable[[float, float], float], Color]] = [
        (lambda x, y: _arc(x, y, cx, cy, r, 6.0, math.radians(38), math.radians(168)), WHITE),
        (lambda x, y: _triangle(x, y, head), WHITE),
        (lambda x, y: _circle(x, y, 25.5, 70.0, 9.5), WHITE),   # the laptop
        (lambda x, y: _circle(x, y, 75.5, 72.0, 7.0), WHITE),   # the always-on machine
        (lambda x, y: _circle(x, y, 50.0, 41.0, 5.0), GLOW),    # the baton, mid-hop
    ]
    rows = []
    for j in range(size):
        y = (j + 0.5) / s
        row = []
        for i in range(size):
            x = (i + 0.5) / s
            bg = cover(_round_rect(x - 50, y - 50, 46, 21))
            if bg <= 0:
                row.append((0, 0, 0, 0))
                continue
            t = y / 100
            col = [TOP[k] * (1 - t) + BOTTOM[k] * t for k in range(3)]
            for dist, colour in shapes:
                a = cover(dist(x, y))
                if a > 0:
                    col = [col[k] * (1 - a) + colour[k] * a for k in range(3)]
            row.append(tuple(int(round(c * 255)) for c in col) + (int(round(bg * 255)),))
        rows.append(row)
    return rows


def write_png(path: Path, size: int = 256) -> Path:
    rows = render(size)
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path


def ensure_icons() -> dict:
    """Cached icon files: {"png": path, "icns": path or None}."""
    folder = home_dir() / "assets"
    png = folder / "nodehop.png"
    if not png.exists():
        write_png(png, 256)
    icns = folder / "nodehop.icns"
    if not icns.exists() and shutil.which("iconutil") and shutil.which("sips"):
        big = write_png(folder / "nodehop-1024.png", 1024)
        with tempfile.TemporaryDirectory() as tmp:
            iconset = Path(tmp) / "nodehop.iconset"
            iconset.mkdir()
            for px in (16, 32, 128, 256, 512):
                for scale in (1, 2):
                    out = iconset / (f"icon_{px}x{px}" + ("@2x" if scale == 2 else "") + ".png")
                    subprocess.run(["sips", "-z", str(px * scale), str(px * scale), str(big), "--out", str(out)],
                                   capture_output=True, check=False)
            subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns)], capture_output=True, check=False)
    return {"png": png, "icns": icns if icns.exists() else None}
