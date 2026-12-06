"""Private, read-only map for address review. Never fetch network tiles.

Only an operator-provisioned XYZ PNG directory is used. Missing tiles are
reported as a coordinate grid, never presented as a street map. Neither a
marker nor a click authorizes a route point.
"""
from __future__ import annotations

import base64
import io
import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .route_policy import RoutePolicy

ZOOM = 16
WIDTH = 512
HEIGHT = 320
TILE = 256
WORLD = TILE * 2 ** ZOOM
MAX_TILE_BYTES = 512 * 1024


@dataclass(frozen=True)
class ReviewMap:
    left: float
    top: float
    lat: float
    lon: float
    png: str | None

    @property
    def has_streets(self):
        return self.png is not None

    @property
    def marker_x(self):
        return _world(self.lat, self.lon)[0] - self.left

    @property
    def marker_y(self):
        return _world(self.lat, self.lon)[1] - self.top


def _world(lat, lon):
    x = (lon + 180.0) / 360.0 * WORLD
    lat = min(85.05112878, max(-85.05112878, lat))
    y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * WORLD
    return x, y


def _read_tile(root: Path, tx: int, ty: int):
    path = root / str(ZOOM) / str(tx % (2 ** ZOOM)) / (str(ty) + ".png")
    try:
        # Never inspect arbitrary uploaded images or follow a configured
        # directory's symlinks to unrelated paths.
        path = path.resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            return None
        with path.open("rb") as stream:
            content = stream.read(MAX_TILE_BYTES + 1)
        if len(content) > MAX_TILE_BYTES:
            return None
        with Image.open(io.BytesIO(content), formats=["PNG"]) as tile:
            if tile.size != (TILE, TILE):
                return None
            return tile.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def build_review_map(policy: RoutePolicy, lat, lon, directory: str = ""):
    if policy.coordinate_reason(lat, lon) is not None:
        return None
    if not -85.05112878 <= lat <= 85.05112878:
        return None
    x, y = _world(lat, lon)
    left, top = math.floor(x - WIDTH / 2), math.floor(y - HEIGHT / 2)
    fallback = ReviewMap(left, top, lat, lon, None)
    if not directory:
        return fallback
    try:
        root = Path(directory).resolve(strict=True)
        if not root.is_dir():
            return fallback
        canvas = Image.new("RGB", (WIDTH, HEIGHT))
        # Fixed zoom and viewport: at most nine bounded tiles per preview.
        for tx in range(math.floor(left / TILE), math.floor((left + WIDTH - 1) / TILE) + 1):
            for ty in range(math.floor(top / TILE), math.floor((top + HEIGHT - 1) / TILE) + 1):
                if not 0 <= ty < 2 ** ZOOM:
                    return fallback
                tile = _read_tile(root, tx, ty)
                if tile is None:
                    return fallback
                canvas.paste(tile, (tx * TILE - left, ty * TILE - top))
        stream = io.BytesIO()
        canvas.save(stream, format="PNG")
        return ReviewMap(left, top, lat, lon, base64.b64encode(stream.getvalue()).decode("ascii"))
    except (OSError, ValueError, RuntimeError):
        return fallback
