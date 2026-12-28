"""Geographic bounding-box grid subdivision (ports Go grid/grid.go)."""

import math
from dataclasses import dataclass

KM_PER_DEGREE_LAT = 111.32
MIN_COS_LATITUDE = 1e-6


@dataclass(frozen=True, slots=True)
class BoundingBox:
    min_lat: float
    min_lon: float
    max_lat: float
    max_lon: float

    @classmethod
    def parse(cls, value: str) -> "BoundingBox":
        parts = [p.strip() for p in value.split(",")]
        if len(parts) != 4:
            raise ValueError(
                f"invalid bounding box {value!r}: expected format minLat,minLon,maxLat,maxLon"
            )
        vals = [float(p) for p in parts]
        if any(math.isnan(v) or math.isinf(v) for v in vals):
            raise ValueError("bounding box values must be finite numbers")
        bbox = cls(min_lat=vals[0], min_lon=vals[1], max_lat=vals[2], max_lon=vals[3])
        if bbox.min_lat >= bbox.max_lat:
            raise ValueError(f"min_lat ({bbox.min_lat}) must be < max_lat ({bbox.max_lat})")
        if bbox.min_lon >= bbox.max_lon:
            raise ValueError(f"min_lon ({bbox.min_lon}) must be < max_lon ({bbox.max_lon})")
        return bbox


@dataclass(frozen=True, slots=True)
class GridCell:
    lat: float
    lon: float
    row: int
    col: int


def _step_sizes(bbox: BoundingBox, cell_km: float) -> tuple[float, float]:
    if cell_km <= 0 or math.isnan(cell_km) or math.isinf(cell_km):
        raise ValueError("cell_km must be a positive finite number")
    lat_step = cell_km / KM_PER_DEGREE_LAT
    mid_lat_rad = math.radians((bbox.min_lat + bbox.max_lat) / 2.0)
    cos_lat = max(abs(math.cos(mid_lat_rad)), MIN_COS_LATITUDE)
    lon_step = cell_km / (KM_PER_DEGREE_LAT * cos_lat)
    return lat_step, lon_step


def estimate_cell_count(bbox: BoundingBox, cell_km: float) -> int:
    lat_step, lon_step = _step_sizes(bbox, cell_km)
    rows = max(1, math.ceil((bbox.max_lat - bbox.min_lat) / lat_step))
    cols = max(1, math.ceil((bbox.max_lon - bbox.min_lon) / lon_step))
    return rows * cols


def generate_grid_cells(bbox: BoundingBox, cell_km: float) -> list[GridCell]:
    """Generate cell center points covering bbox without unnecessary overlap."""
    lat_step, lon_step = _step_sizes(bbox, cell_km)
    rows = max(1, math.ceil((bbox.max_lat - bbox.min_lat) / lat_step))
    cols = max(1, math.ceil((bbox.max_lon - bbox.min_lon) / lon_step))

    cells: list[GridCell] = []
    for r in range(rows):
        lat = min(bbox.min_lat + (r + 0.5) * lat_step, bbox.max_lat)
        for c in range(cols):
            lon = min(bbox.min_lon + (c + 0.5) * lon_step, bbox.max_lon)
            cells.append(GridCell(lat=round(lat, 6), lon=round(lon, 6), row=r, col=c))
    return cells


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in meters between two WGS84 coordinates."""
    earth_radius_m = 6_371_000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * earth_radius_m * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
