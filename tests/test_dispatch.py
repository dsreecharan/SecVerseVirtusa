from __future__ import annotations

from dataclasses import replace

import pytest

from app.dispatch import DispatchCenter
from app.map_services import TileCache, latlon_to_world_px, world_px_to_latlon
from app.settings import Settings


def test_web_mercator_round_trip_and_tile_cache_bounds(tmp_path):
    wx, wy = latlon_to_world_px(17.4425, 78.3845, 13)
    lat, lon = world_px_to_latlon(wx, wy, 13)
    assert abs(lat - 17.4425) < 1e-6
    assert abs(lon - 78.3845) < 1e-6

    cache = TileCache(tmp_path)
    path = cache.tile_path("street", 13, 5879, 3678)
    assert path.is_relative_to(tmp_path.resolve())
    bhuvan_path = cache.tile_path("bhuvan", 13, 5879, 3678)
    assert bhuvan_path.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError):
        cache.tile_path("../etc", 13, 0, 0)
    with pytest.raises(ValueError):
        cache.tile_path("street", 13, 999999, 0)


def test_dispatch_nearest_prefers_als_for_p1_and_non_divert_hospital():
    center = DispatchCenter.demo()
    call = center.add_incoming_call()
    assert call.priority == "P1 Critical"
    result = center.dispatch_nearest(call.call_id)
    assert result is not None
    unit, hospital = result
    assert unit.tier in {"ALS", "CCT"}
    assert unit.status == "En Route"
    assert call.status == "Dispatched"
    assert hospital.status != "Divert"


def test_dispatch_follows_road_waypoints_and_completes_lifecycle():
    center = DispatchCenter.demo()
    call = center.find_call("CALL-409")
    assert call is not None
    center.set_unit_route("ALS-101", "to_call", [(17.450, 78.385), (call.lat, call.lon)], 2.1, 3)
    assert center.unit_eta_minutes(center.find_unit("ALS-101")) == 3
    for _ in range(180):
        center.step(1.0)
        if call.status == "Cleared":
            break
    assert call.status == "Cleared"
    assert center.find_unit("ALS-101").status == "Available"


def test_assign_hospital_and_osm_recenter():
    center = DispatchCenter.demo()
    assert not center.assign_hospital("CALL-409", "HOSP-05")
    assert center.assign_hospital("CALL-409", "HOSP-01")
    assert center.find_call("CALL-409").hospital_id == "HOSP-01"

    center.recenter_sector(12.9716, 77.5946)
    count = center.set_hospitals_from_osm([
        {"name": "St. Martha's Hospital", "lat": 12.973, "lon": 77.586, "capability": "Emergency · 24/7"},
        {"name": "Manipal Hospital", "lat": 12.959, "lon": 77.648, "capability": "Hospital ED"},
    ])
    assert count == 2
    assert center.hospitals[0].source == "OpenStreetMap"


def test_operator_dispatch_ui_page_renders_and_dispatches(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui import PAGES, Window

    application = QApplication.instance() or QApplication([])
    assert application
    assert "Operator dispatch" in PAGES
    window = Window(replace(Settings.local(), data=tmp_path), listen=False, start_worker=False)
    try:
        assert not window.live_map_network
        window.stack.setCurrentIndex(4)
        window.show()
        application.processEvents()
        assert window.dispatch_map.height() >= 210
        assert window.dispatch_map.geometry().bottom() <= window.dispatch_tabs.geometry().top()
        assert window.dispatch_detail.parentWidget().geometry().bottom() <= window.calls_table.geometry().top()
        assert window.calls_table.rowCount() >= 4
        assert window.units_table.rowCount() == 5
        assert window.hospitals_table.rowCount() == 5
        window.dispatch_map.set_style("satellite")
        assert window.dispatch_map.style_key == "satellite"
        window.dispatch_map.step_zoom(1)
        assert window.dispatch_map.zoom == 14
        initial_calls = window.calls_table.rowCount()
        assert "112" in window.cad_new_call.text()
        window.simulate_112_call()
        assert window.calls_table.rowCount() == initial_calls + 1
        window.dispatch_selected_call()
        assert window.dispatch.find_call(window.selected_call_id).status == "Dispatched"
        window.clear_selected_call()
        assert window.calls_table.rowCount() == initial_calls
    finally:
        window.close()
