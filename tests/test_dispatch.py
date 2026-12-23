from __future__ import annotations

from dataclasses import replace

from app.dispatch import DispatchCenter
from app.settings import Settings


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


def test_dispatch_lifecycle_advances_en_route_to_cleared():
    center = DispatchCenter.demo()
    call = center.find_call("CALL-409")
    assert call is not None
    for _ in range(180):
        center.step(1.0)
        if call.status == "Cleared":
            break
    assert call.status == "Cleared"
    assert center.find_unit("ALS-101").status == "Available"


def test_assign_hospital_rejects_divert_hospital():
    center = DispatchCenter.demo()
    assert not center.assign_hospital("CALL-409", "HOSP-04")
    assert center.assign_hospital("CALL-409", "HOSP-05")
    assert center.find_call("CALL-409").hospital_id == "HOSP-05"


def test_operator_dispatch_ui_page_renders_and_dispatches(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from app.ui import PAGES, Window

    application = QApplication.instance() or QApplication([])
    assert application
    assert "Operator dispatch" in PAGES
    window = Window(replace(Settings.local(), data=tmp_path), listen=False, start_worker=False)
    try:
        assert window.calls_table.rowCount() >= 4
        assert window.units_table.rowCount() == 5
        assert window.hospitals_table.rowCount() == 5
        initial_calls = window.calls_table.rowCount()
        window.simulate_911_call()
        assert window.calls_table.rowCount() == initial_calls + 1
        window.dispatch_selected_call()
        assert window.dispatch.find_call(window.selected_call_id).status == "Dispatched"
        window.clear_selected_call()
        assert window.calls_table.rowCount() == initial_calls
    finally:
        window.close()
