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


def test_web_operator_dashboard_and_strict_rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from threading import Thread
    import requests
    from PySide6.QtWidgets import QApplication
    from app.transfer_relay import RelayServer, RelayStore
    from app.ui import PAGES, Window
    from scripts.handover_demo import credentials, seed_encounter

    # 1. Operator app is removed from the Windows desktop navigation
    application = QApplication.instance() or QApplication([])
    assert application
    assert "Operator dispatch" not in PAGES
    window = Window(replace(Settings.local(), data=tmp_path / "qt"), listen=False, start_worker=False)
    try:
        assert not hasattr(window, "dispatch_map")
    finally:
        window.close()

    # 2. Web portal enforces RBAC between operator and hospital staff roles on same server
    desktop = tmp_path / "desktop"
    desktop.mkdir(parents=True)
    seed_encounter(DispatchCenter and __import__("app.storage", fromlist=["Store"]).Store(desktop))
    auth = credentials(tmp_path)
    store = RelayStore(tmp_path / "relay.sqlite3", bytes.fromhex(auth["key"]))
    with RelayServer(0, store, auth["sender"], auth["hospitals"], desktop_data=desktop, live_network=False) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with requests.Session() as s:
                s.trust_env = False
                op_h = {"Authorization": f"Bearer {auth['sender']}"}
                hosp_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}

                assert s.get(f"{url}/api/operator/state", timeout=5).status_code == 401
                assert s.get(f"{url}/api/session", headers=op_h, timeout=5).json()["role"] == "operator"
                assert s.get(f"{url}/api/session", headers=hosp_h, timeout=5).json()["role"] == "hospital"

                # Cross-role access strictly forbidden (403)
                assert s.get(f"{url}/api/operator/state", headers=hosp_h, timeout=5).status_code == 403
                assert s.post(f"{url}/api/operator/dispatch", json={"action": "new_call"}, headers=hosp_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/operator/tile/street/13/5879_3678.png", headers=hosp_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/inbox", headers=op_h, timeout=5).status_code == 403

                # Operator can dispatch 112 calls and queue/deliver handover on the web server
                st = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5)
                assert st.status_code == 200
                payload = st.json()
                assert len(payload["encounters"]) == 1
                enc_id = payload["encounters"][0]["id"]
                added = s.post(f"{url}/api/operator/dispatch", json={"action": "new_call"}, headers=op_h, timeout=5).json()
                new_call_id = added["dispatch"]["calls"][0]["call_id"]
                dispatched = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "dispatch_nearest", "call_id": new_call_id},
                    headers=op_h, timeout=5,
                ).json()
                assert dispatched["dispatch"]["calls"][0]["status"] == "Dispatched"

                delivered = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "auto_deliver", "encounter_id": enc_id, "facility": "demo-fhir"},
                    headers=op_h, timeout=5,
                ).json()
                assert delivered["transfers"][0]["state"] == "accepted"

                # Hospital staff dashboard sees imported FHIR chart details
                detail = s.get(f"{url}/api/charts/{enc_id}/detail", headers=hosp_h, timeout=5)
                assert detail.status_code == 200
                assert any(m["name"].lower() == "ondansetron" for m in detail.json()["medications"])
        finally:
            server.shutdown()
            thread.join()


def test_common_cloud_three_role_rbac_navigation_and_host_allowlist(tmp_path, monkeypatch):
    from threading import Thread
    import requests
    from app.handover_transfer import local_ambulance_tokens
    from app.transfer_relay import RelayServer, RelayStore
    from app.storage import Store
    from scripts.handover_demo import CREDENTIALS_FILE, credentials, seed_encounter

    desktop = tmp_path / "desktop"
    desktop.mkdir(parents=True)
    seed_encounter(Store(desktop))
    auth = credentials(tmp_path)
    assert "ALS-104" in auth["ambulances"]

    monkeypatch.setenv("SECVERSE_LOCAL_RELAY_CREDENTIALS", str(tmp_path / CREDENTIALS_FILE))
    monkeypatch.setenv("SECVERSE_RELAY_URL", "http://127.0.0.1:48509")
    monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
    amb_tokens = local_ambulance_tokens(("http://127.0.0.1:48509", auth["sender"]))
    assert amb_tokens["ALS-104"] == auth["ambulances"]["ALS-104"]

    store = RelayStore(tmp_path / "relay.sqlite3", bytes.fromhex(auth["key"]))
    with RelayServer(
        0,
        store,
        auth["sender"],
        auth["hospitals"],
        ambulance_tokens=auth["ambulances"],
        desktop_data=desktop,
        live_network=False,
        allowed_host="ems.secverse.local,127.0.0.1",
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with requests.Session() as s:
                s.trust_env = False
                op_h = {"Authorization": f"Bearer {auth['sender']}"}
                hosp_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
                amb_h = {"Authorization": f"Bearer {auth['ambulances']['ALS-104']}"}

                # Host header allowlisting rejects arbitrary Host, accepts listed host
                assert s.get(f"{url}/", headers={"Host": "evil.example:48509"}, timeout=5).status_code == 400
                assert s.get(
                    f"{url}/api/session",
                    headers={"Host": f"ems.secverse.local:{server.server_port}", **amb_h},
                    timeout=5,
                ).status_code == 200

                # 3 distinct RBAC roles at /api/session
                amb_sess = s.get(f"{url}/api/session", headers=amb_h, timeout=5).json()
                assert amb_sess["role"] == "ambulance"
                assert amb_sess["unit_id"] == "ALS-104"
                assert s.get(f"{url}/api/session", headers=op_h, timeout=5).json()["role"] == "operator"
                assert s.get(f"{url}/api/session", headers=hosp_h, timeout=5).json()["role"] == "hospital"

                # Cross-role endpoints strictly return 403
                assert s.get(f"{url}/api/operator/state", headers=amb_h, timeout=5).status_code == 403
                assert s.post(f"{url}/api/operator/dispatch", json={"action": "new_call"}, headers=amb_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/inbox", headers=amb_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/ambulance/state", headers=op_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/ambulance/state", headers=hosp_h, timeout=5).status_code == 403
                assert s.post(f"{url}/api/ambulance/action", json={"action": "arrived_scene"}, headers=hosp_h, timeout=5).status_code == 403

                # Operator adds a new 112 call and explicitly assigns ALS-104
                added = s.post(f"{url}/api/operator/dispatch", json={"action": "new_call"}, headers=op_h, timeout=5).json()
                call_id = added["dispatch"]["calls"][0]["call_id"]
                dispatched = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "dispatch_nearest", "call_id": call_id, "unit_id": "ALS-104"},
                    headers=op_h,
                    timeout=5,
                ).json()
                call_row = next(c for c in dispatched["dispatch"]["calls"] if c["call_id"] == call_id)
                assert call_row["assigned_unit_id"] == "ALS-104"

                # Hospital inbox displays ALS-104 as incoming before arrival
                inbox = s.get(f"{url}/api/inbox", headers=hosp_h, timeout=5).json()
                assert any(u["unit_id"] == "ALS-104" for u in inbox["incoming_units"])

                # Ambulance MDT receives live navigation ("To Scene") & transitions workflow
                amb_st = s.get(f"{url}/api/ambulance/state", headers=amb_h, timeout=5).json()
                assert amb_st["active_call"]["call_id"] == call_id
                assert amb_st["navigation"]["leg"] == "To Scene"
                assert len(amb_st["navigation"]["route_points"]) >= 2

                # Live GPS update + hospital override + scene/transport/clear transitions
                gps_st = s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "update_location", "lat": 17.445, "lon": 78.382, "speed_kmh": 52},
                    headers=amb_h,
                    timeout=5,
                )
                assert gps_st.status_code == 200
                assert abs(gps_st.json()["unit"]["lat"] - 17.445) < 1e-6

                on_scene = s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "arrived_scene"},
                    headers=amb_h,
                    timeout=5,
                ).json()
                assert on_scene["unit"]["status"] == "On Scene"
                assert on_scene["navigation"]["leg"] == "On Scene"

                transporting = s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "begin_transport", "hospital_id": "HOSP-02"},
                    headers=amb_h,
                    timeout=5,
                ).json()
                assert transporting["unit"]["status"] == "Transporting"
                assert transporting["target_hospital"]["hospital_id"] == "HOSP-02"
                assert transporting["navigation"]["leg"] == "To Hospital"

                cleared = s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "arrived_hospital"},
                    headers=amb_h,
                    timeout=5,
                ).json()
                assert cleared["unit"]["status"] == "Available"
                assert cleared["active_call"] is None
                assert cleared["navigation"]["leg"] == "Standby"
        finally:
            server.shutdown()
            thread.join()
