from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from pathlib import Path

TILE_SIZE = 256
MIN_ZOOM = 4
MAX_ZOOM = 18
USER_AGENT = "SecVerseEdge/1.0 (offline-first-clinical-cad)"

TILE_STYLES = {
    "street": (
        "Street (GMaps)",
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
    ),
    "osm": ("OSM", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"),
    "bhuvan": (
        "ISRO Bhuvan",
        "https://bhuvan-vec1.nrsc.gov.in/bhuvan/gwc/service/wmts?"
        "SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0&LAYER=india3&STYLE=&"
        "TILEMATRIXSET=EPSG:900913&TILEMATRIX=EPSG:900913:{z}&TILEROW={y}&TILECOL={x}&FORMAT=image/png",
    ),
    "dark": (
        "Dark CAD",
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    ),
    "satellite": (
        "Satellite",
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    ),
}


def clamp_lat(lat: float) -> float:
    return max(-85.0511, min(85.0511, lat))


def wrap_lon(lon: float) -> float:
    return ((lon + 180.0) % 360.0) - 180.0


def latlon_to_world_px(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Convert WGS-84 coordinates into Web Mercator world pixel coordinates."""
    lat_r = math.radians(clamp_lat(lat))
    scale = TILE_SIZE * (2 ** zoom)
    x = (wrap_lon(lon) + 180.0) / 360.0 * scale
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * scale
    return x, y


def world_px_to_latlon(wx: float, wy: float, zoom: int) -> tuple[float, float]:
    """Convert Web Mercator world pixel coordinates back into WGS-84 (lat, lon)."""
    scale = TILE_SIZE * (2 ** zoom)
    lon = wrap_lon((wx / scale) * 360.0 - 180.0)
    n = math.pi - 2.0 * math.pi * (wy / scale)
    lat = math.degrees(math.atan(0.5 * (math.exp(n) - math.exp(-n))))
    return clamp_lat(lat), lon


def latlon_to_tile(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    """Convert WGS-84 (lat, lon) into slippy map tile (x, y) indices at zoom."""
    wx, wy = latlon_to_world_px(lat, lon, zoom)
    n = 2 ** zoom
    tx = max(0, min(n - 1, int(wx // TILE_SIZE)))
    ty = max(0, min(n - 1, int(wy // TILE_SIZE)))
    return tx, ty


class TileCache:
    """Thread-safe disk cache for slippy map tiles with path canonicalization."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def prefetch_sector(
        self,
        lat: float,
        lon: float,
        *,
        styles: tuple[str, ...] = ("street", "osm", "bhuvan"),
        zooms: tuple[int, ...] = (12, 13, 14),
        radius_tiles: int = 1,
    ) -> int:
        """Download and cache surrounding map tiles for fully offline emergency deployments."""
        fetched = 0
        for style in styles:
            if style not in TILE_STYLES:
                continue
            for z in zooms:
                cx, cy = latlon_to_tile(lat, lon, z)
                max_tile = (2 ** z) - 1
                for dx in range(-radius_tiles, radius_tiles + 1):
                    for dy in range(-radius_tiles, radius_tiles + 1):
                        x = max(0, min(max_tile, cx + dx))
                        y = max(0, min(max_tile, cy + dy))
                        if self.get_cached(style, z, x, y) is None:
                            if self.fetch_tile(style, z, x, y):
                                fetched += 1
        return fetched

    def tile_path(self, style: str, z: int, x: int, y: int) -> Path:
        if style not in TILE_STYLES:
            raise ValueError(f"Unsupported map style: {style}")
        max_tile = (2 ** z) - 1
        if not (MIN_ZOOM <= z <= MAX_ZOOM and 0 <= x <= max_tile and 0 <= y <= max_tile):
            raise ValueError("Tile coordinates out of bounds")
        path = (self.root / "v2" / style / str(z) / str(x) / f"{y}.png").resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Tile cache path escaped root directory")
        return path

    def get_cached(self, style: str, z: int, x: int, y: int) -> bytes | None:
        path = self.tile_path(style, z, x, y)
        if path.is_file() and path.stat().st_size > 0:
            return path.read_bytes()
        return None

    def fetch_tile(self, style: str, z: int, x: int, y: int) -> bytes | None:
        path = self.tile_path(style, z, x, y)
        if path.is_file() and path.stat().st_size > 0:
            return path.read_bytes()
        url = TILE_STYLES[style][1].format(z=z, x=x, y=y)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=6) as response:
                data = response.read()
        except (OSError, RuntimeError, ValueError):
            return None
        if not data:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return data


def osrm_driving_route(
    start_lat: float, start_lon: float, end_lat: float, end_lon: float
) -> tuple[list[tuple[float, float]], float, int] | None:
    """Fetch a road-following driving polyline, distance (km), and ETA (min) from OSRM."""
    coords = f"{start_lon:.6f},{start_lat:.6f};{end_lon:.6f},{end_lat:.6f}"
    url = f"https://router.project-osrm.org/route/v1/driving/{coords}?overview=full&geometries=geojson"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=6) as response:
            payload = json.loads(response.read().decode("utf-8"))
        routes = payload.get("routes") or []
        if not routes:
            return None
        route = routes[0]
        points = [(float(lat), float(lon)) for lon, lat in route["geometry"]["coordinates"]]
        dist_km = float(route["distance"]) / 1000.0
        eta_min = max(1, round(float(route["duration"]) / 60.0))
        return points, dist_km, eta_min
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None


def nominatim_search(query: str) -> tuple[float, float, str] | None:
    """Resolve a city, street, or landmark query to (lat, lon, display_name) via Nominatim."""
    cleaned = query.strip()
    if not cleaned:
        return None
    params = urllib.parse.urlencode({"q": cleaned, "format": "json", "limit": 1})
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=7) as response:
            rows = json.loads(response.read().decode("utf-8"))
        if not rows:
            return None
        top = rows[0]
        return float(top["lat"]), float(top["lon"]), str(top.get("display_name") or cleaned)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None


def overpass_nearby_hospitals(lat: float, lon: float, radius_m: int = 8000, limit: int = 8) -> list[dict]:
    """Query OpenStreetMap Overpass for real nearby hospitals around (lat, lon)."""
    query = (
        f"[out:json][timeout:10];"
        f"(node[amenity=hospital](around:{radius_m},{lat:.5f},{lon:.5f});"
        f"way[amenity=hospital](around:{radius_m},{lat:.5f},{lon:.5f}););"
        f"out center {limit};"
    )
    url = f"https://overpass-api.de/api/interpreter?data={urllib.parse.quote(query)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, RuntimeError, ValueError):
        return []
    results = []
    seen_names: set[str] = set()
    for element in payload.get("elements", []):
        tags = element.get("tags") or {}
        name = str(tags.get("name") or "").strip()
        if not name or name.casefold() in seen_names:
            continue
        coords = element if "lat" in element and "lon" in element else element.get("center") or {}
        if "lat" not in coords or "lon" not in coords:
            continue
        seen_names.add(name.casefold())
        emergency = str(tags.get("emergency") or "").casefold()
        capability = "Emergency · 24/7" if emergency in {"yes", "true"} else "Hospital ED"
        results.append({
            "name": name,
            "lat": float(coords["lat"]),
            "lon": float(coords["lon"]),
            "capability": capability,
        })
        if len(results) >= limit:
            break
    return results
