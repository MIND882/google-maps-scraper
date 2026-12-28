"""Tests for bounding-box grid subdivision and haversine distance (P3)."""

import pytest

from app.scraping.grid import (
    BoundingBox,
    estimate_cell_count,
    generate_grid_cells,
    haversine_meters,
)


def test_parse_valid_bounding_box() -> None:
    bbox = BoundingBox.parse("19.00, 72.80, 19.05, 72.85")
    assert bbox.min_lat == 19.00
    assert bbox.max_lon == 72.85


def test_parse_invalid_bounding_box_raises() -> None:
    with pytest.raises(ValueError):
        BoundingBox.parse("19.0,72.8")
    with pytest.raises(ValueError):
        BoundingBox.parse("19.1,72.8,19.0,72.9")


def test_grid_cells_cover_bbox_without_duplicates() -> None:
    bbox = BoundingBox.parse("19.00,72.80,19.02,72.82")
    cells = generate_grid_cells(bbox, cell_km=1.0)
    assert len(cells) == estimate_cell_count(bbox, cell_km=1.0)
    assert len(cells) >= 4
    coords = {(c.lat, c.lon) for c in cells}
    assert len(coords) == len(cells)
    for cell in cells:
        assert bbox.min_lat <= cell.lat <= bbox.max_lat
        assert bbox.min_lon <= cell.lon <= bbox.max_lon


def test_haversine_meters() -> None:
    assert haversine_meters(19.0760, 72.8777, 19.0760, 72.8777) == pytest.approx(0.0, abs=0.1)
    # ~1 degree latitude ≈ 111.195 km
    dist = haversine_meters(19.0, 72.0, 20.0, 72.0)
    assert 111_000 < dist < 111_400
