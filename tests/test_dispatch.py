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


def test_offline_first_ambulance_clinical_sync_dispatch_siren_and_operator_feed(tmp_path, monkeypatch):
    from threading import Thread
    import requests
    from PySide6.QtWidgets import QApplication
    from app.ambulance_sync import OfflineSyncOutbox
    from app.encounters import Encounters
    from app.settings import Settings
    from app.storage import Store
    from app.transfer_relay import RelayServer, RelayStore
    from app.ui import DISPATCH_PAGE, Window
    from scripts.handover_demo import credentials

    root = tmp_path / "relay"
    root.mkdir()
    desktop = tmp_path / "desktop"
    desktop.mkdir()
    auth = credentials(root)
    relay_store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))

    with RelayServer(
        0, relay_store, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False,
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            hosp_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            amb_tok = auth["ambulances"]["ALS-104"]
            amb_h = {"Authorization": f"Bearer {amb_tok}"}

            # 1) Operator adds call and dispatches ALS-104
            with requests.Session() as s:
                s.trust_env = False
                call_id = s.post(f"{url}/api/operator/dispatch", json={"action": "new_call"}, headers=op_h, timeout=5).json()["dispatch"]["calls"][0]["call_id"]
                s.post(f"{url}/api/operator/dispatch", json={"action": "dispatch_nearest", "call_id": call_id, "unit_id": "ALS-104"}, headers=op_h, timeout=5)

            # 2) Ambulance online poll detects brand-new dispatch call (triggers alert)
            outbox = OfflineSyncOutbox(desktop)
            first = outbox.sync(url, amb_tok, "ALS-104")
            assert first["online"] is True
            assert first["new_call"] is not None and first["new_call"]["call_id"] == call_id
            assert first["state"]["navigation"]["leg"] == "To Scene"

            # 3) Network goes offline: Ambulance still documents encounters + queues arrived_scene locally
            enc = Encounters(Store(desktop), lambda _t: [])
            enc.start()
            enc.handle("Patient reports severe left shoulder pain.")
            enc.handle("Blood pressure is 90 over 60 mmHg.")
            enc.handle("Epinephrine 1 mg pushed intravenously.")
            enc.handle("Confirm all entries")
            outbox.queue_clinical_snapshot("ALS-104", enc.active(), call_id)
            outbox.queue_dispatch_action("ALS-104", "arrived_scene")

            offline_res = outbox.sync("http://127.0.0.1:9", amb_tok, "ALS-104")
            assert offline_res["online"] is False
            assert offline_res["pending_clinical"] == 1
            assert offline_res["pending_actions"] == 1
            # Cached state reflects optimistic local "On Scene" transition even while offline!
            assert offline_res["state"]["unit"]["status"] == "On Scene"

            # 4) Network reconnects: queued crew action & clinical snapshot automatically flush to Operator & Hospital
            reconnected = outbox.sync(url, amb_tok, "ALS-104")
            assert reconnected["online"] is True
            assert reconnected["pending_clinical"] == 0
            assert reconnected["pending_actions"] == 0
            assert reconnected["state"]["unit"]["status"] == "On Scene"

            with requests.Session() as s:
                s.trust_env = False
                # RBAC: ALS-104 cannot forge ALS-101 clinical updates; Hospital cannot write to /api/ambulance
                spoof = s.put(f"{url}/api/ambulance/live-encounter",
                              json={"unit_id": "ALS-101", "encounter_id": enc.active()["id"], "revision": 1},
                              headers=amb_h, timeout=5)
                assert spoof.status_code == 403
                assert s.put(f"{url}/api/ambulance/live-encounter",
                             json={"unit_id": "ALS-104", "encounter_id": enc.active()["id"], "revision": 1},
                             headers=hosp_h, timeout=5).status_code == 403

                op_state = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5).json()
                live = op_state["live_clinical"]
                assert len(live) == 1 and live[0]["unit_id"] == "ALS-104"
                assert any(m["label"].lower() == "epinephrine" and m["dose"] == "1" for m in live[0]["medications"])
                assert any(v["value"] == "90/60" for v in live[0]["vitals"])
                assert any("shoulder pain" in f["label"].lower() for f in live[0]["findings"])

                hosp_inbox = s.get(f"{url}/api/inbox", headers=hosp_h, timeout=5).json()
                incoming_104 = next(u for u in hosp_inbox["incoming_units"] if u["unit_id"] == "ALS-104")
                assert incoming_104["live_clinical"] is not None
                assert any(v["value"] == "90/60" for v in incoming_104["live_clinical"]["vitals"])

            # 5) Desktop Windows Ambulance UI integrates Dispatch page + siren banner cleanly
            monkeypatch.setenv("SECVERSE_NO_EMBEDDED_RELAY", "1")
            monkeypatch.setenv("SECVERSE_RELAY_URL", url)
            monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
            monkeypatch.setenv("SECVERSE_LOCAL_RELAY_CREDENTIALS", str(root / "credentials.json"))
            app = QApplication.instance() or QApplication([])
            siren_calls = []
            monkeypatch.setattr("app.dispatch_ui.play_chime", lambda kind="dispatch", **_kw: siren_calls.append(kind))
            win = Window(Settings(tmp_path / "models", desktop), listen=False, start_worker=False)
            try:
                win.navigate(DISPATCH_PAGE)
                assert win.stack.currentIndex() == DISPATCH_PAGE
                win._on_dispatch_alert({
                    "unit_id": "ALS-104",
                    "call": {"call_id": call_id, "priority": "P1 Critical", "location": "Cable Bridge", "complaint": "Trauma"},
                    "hospital": {"name": "Medicover"},
                    "navigation": {"instruction": "Head SW (1.4 km)", "eta_min": 2},
                })
                assert not win.dispatch_alert_card.isHidden()
                win._dismiss_dispatch_alert()
                assert win.dispatch_alert_card.isHidden()
                win.update_snapshot(enc.active())
            finally:
                win.close()
        finally:
            server.shutdown()
            thread.join()


def test_separate_web_portals_login_log_and_unified_realtime_map(tmp_path, monkeypatch):
    from threading import Thread
    import requests
    from PySide6.QtWidgets import QApplication
    from app.ambulance_sync import OfflineSyncOutbox
    from app.settings import Settings
    from app.transfer_relay import RelayServer, RelayStore
    from app.ui import DISPATCH_PAGE, Window
    from scripts.handover_demo import credentials

    root = tmp_path / "relay"
    root.mkdir()
    desktop = tmp_path / "desktop"
    desktop.mkdir()
    auth = credentials(root)
    relay_store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))

    with RelayServer(
        0, relay_store, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False,
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            hosp_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            pdf_hosp_h = {"Authorization": f"Bearer {auth['hospitals']['demo-pdf']}"}
            amb_tok = auth["ambulances"]["ALS-104"]
            amb_h = {"Authorization": f"Bearer {amb_tok}"}

            with requests.Session() as s:
                s.trust_env = False

                # 1) Dedicated HTML routes serve the Web App portal cleanly
                for route in ("/", "/operator", "/hospital", "/ambulance"):
                    page = s.get(f"{url}{route}", timeout=5)
                    assert page.status_code == 200
                    assert "SecVerse" in page.text

                # 2) Portal-level RBAC + Login Audit Log recording (SUCCESS / DENIED / FAILED)
                assert s.get(f"{url}/api/session?portal=operator&client=web-app",
                             headers={"Authorization": "Bearer wrong-token"}, timeout=5).status_code == 401
                assert s.get(f"{url}/api/session?portal=hospital&client=web-app",
                             headers=op_h, timeout=5).status_code == 403
                assert s.get(f"{url}/api/session?portal=operator&client=web-app",
                             headers=hosp_h, timeout=5).status_code == 403

                op_sess = s.get(f"{url}/api/session?portal=operator&client=web-app", headers=op_h, timeout=5)
                assert op_sess.status_code == 200
                hosp_sess = s.get(f"{url}/api/session?portal=hospital&client=web-app", headers=hosp_h, timeout=5)
                assert hosp_sess.status_code == 200

                # 3) Windows Ambulance sync records its own windows-app login cleanly (once per session)
                outbox = OfflineSyncOutbox(desktop)
                sync_res = outbox.sync(url, amb_tok, "ALS-104")
                assert sync_res["online"] is True

                # 4) Operator sees cross-role login audit entries; Hospital sees only its own logins
                op_state = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5).json()
                statuses = {(e["role"], e["portal"], e["status"]) for e in op_state["logins"]}
                assert ("unknown", "/api/session", "FAILED") in statuses
                assert ("operator", "/hospital", "DENIED") in statuses
                assert ("hospital", "/operator", "DENIED") in statuses
                assert ("operator", "/operator", "SUCCESS") in statuses
                assert ("hospital", "/hospital", "SUCCESS") in statuses
                assert ("ambulance", "/ambulance", "SUCCESS") in statuses
                assert any(
                    e["actor"] == "ALS-104" and e["status"] == "SUCCESS" and "windows-app" in e["detail"]
                    for e in op_state["logins"]
                )

                hosp_inbox = s.get(f"{url}/api/inbox", headers=hosp_h, timeout=5).json()
                assert hosp_inbox["logins"]
                assert all(e["actor"] == "demo-fhir" for e in hosp_inbox["logins"])
                pdf_inbox = s.get(f"{url}/api/inbox", headers=pdf_hosp_h, timeout=5).json()
                assert pdf_inbox["logins"] == []

                # 5) Unified Real-Time Map synchronization across Operator Web, Hospital Web, & Windows Ambulance
                style_res = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "set_map_style", "style": "bhuvan"},
                    headers=op_h,
                    timeout=5,
                )
                assert style_res.status_code == 200
                op_after = style_res.json()
                amb_after = s.get(f"{url}/api/ambulance/state", headers=amb_h, timeout=5).json()
                hosp_after = s.get(f"{url}/api/inbox", headers=hosp_h, timeout=5).json()

                assert op_after["dispatch"]["map_style"] == "bhuvan"
                assert amb_after["map_style"] == "bhuvan"
                assert hosp_after["map_data"]["map_style"] == "bhuvan"
                assert len(amb_after["all_calls"]) == len(op_after["dispatch"]["calls"])
                assert len(amb_after["all_ambulances"]) == len(op_after["dispatch"]["ambulances"])
                assert len(amb_after["hospitals"]) == len(op_after["dispatch"]["hospitals"])
                assert hosp_after["map_data"]["calls"]
                assert all(
                    h["exchange_facility"] == "demo-fhir"
                    for h in hosp_after["map_data"]["hospitals"]
                )
                assert all(
                    u["target_hospital_id"] in {h["hospital_id"] for h in hosp_after["map_data"]["hospitals"]}
                    for u in hosp_after["map_data"]["ambulances"]
                )

                # Hospital tile endpoint enforces Hospital RBAC
                assert s.get(f"{url}/api/inbox/tile/street/13/5879_3678.png", timeout=5).status_code in (401, 403)
                assert s.get(f"{url}/api/inbox/tile/street/13/5879_3678.png", headers=op_h, timeout=5).status_code in (401, 403)

            # 6) Desktop Windows App connects cleanly to /operator and /hospital Web App URLs
            monkeypatch.setenv("SECVERSE_NO_EMBEDDED_RELAY", "1")
            monkeypatch.setenv("SECVERSE_RELAY_URL", url)
            monkeypatch.setenv("SECVERSE_RELAY_TOKEN", auth["sender"])
            monkeypatch.setenv("SECVERSE_LOCAL_RELAY_CREDENTIALS", str(root / "credentials.json"))
            opened_urls = []
            monkeypatch.setattr("app.transfer_ui.QDesktopServices.openUrl", lambda qurl: opened_urls.append(qurl.toString()) or True)

            from app.ui import PAGES
            assert "Active call & nav" in PAGES
            assert "Hospital exchange" not in PAGES
            assert "112 Dispatch & Nav" not in PAGES

            app = QApplication.instance() or QApplication([])
            win = Window(Settings(tmp_path / "models", desktop), listen=False, start_worker=False)
            try:
                win.navigate(DISPATCH_PAGE)
                assert win.heading.text() == "Active call & nav"
                win.transfer_panel.open_portal("operator")
                win.transfer_panel.open_portal("hospital")
                assert f"{url}/operator" in opened_urls
                assert f"{url}/hospital" in opened_urls
            finally:
                win.close()
        finally:
            server.shutdown()
            thread.join()


def test_production_mode_911_intake_capacity_persistence_and_healthz(tmp_path):
    from threading import Thread
    import requests
    from app.transfer_relay import RelayServer, RelayStore
    from scripts.handover_demo import credentials

    root = tmp_path / "relay_prod"
    root.mkdir()
    desktop = tmp_path / "desktop_prod"
    desktop.mkdir()
    auth = credentials(root)
    db_path = root / "relay.sqlite3"
    key = bytes.fromhex(auth["key"])

    # Phase 1: Start relay in production=True (no synthetic sample calls or auto-simulation)
    store1 = RelayStore(db_path, key)
    with RelayServer(
        0, store1, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False, production=True,
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            fhir_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            pdf_h = {"Authorization": f"Bearer {auth['hospitals']['demo-pdf']}"}

            with requests.Session() as s:
                s.trust_env = False
                # Unauthenticated readiness probe works for cloud/LB checks without leaking tokens
                hz = s.get(f"{url}/healthz", timeout=5)
                assert hz.status_code == 200
                hz_data = hz.json()
                assert hz_data["status"] == "ok"
                assert hz_data["production"] is True
                assert hz_data["active_calls"] == 0

                # Custom 112 intake with caller callback (ANI), location pin, triage notes, auto-dispatch
                created = s.post(
                    f"{url}/api/operator/dispatch",
                    json={
                        "action": "create_call",
                        "caller_phone": "+919849012345",
                        "priority": "P1 Critical",
                        "complaint": "STEMI chest pain",
                        "location": "Jubilee Hills Road 36",
                        "lat": 17.431,
                        "lon": 78.409,
                        "triage_notes": "Diaphoretic, conscious",
                        "auto_dispatch": True,
                    },
                    headers=op_h,
                    timeout=5,
                )
                assert created.status_code == 200
                state = created.json()["dispatch"]
                assert state["production_mode"] is True
                assert state["auto_simulate"] is False
                assert len(state["calls"]) == 1
                call = state["calls"][0]
                assert call["caller_phone"] == "+919849012345"
                assert call["status"] == "Dispatched"
                unit_id = call["assigned_unit_id"]
                assert unit_id is not None
                amb_h = {"Authorization": f"Bearer {auth['ambulances'][unit_id]}"}

                # Crew acknowledges dispatch & posts a radio note
                ack_state = s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "acknowledge"},
                    headers=amb_h,
                    timeout=5,
                ).json()
                assert ack_state["active_call"]["acknowledged"] is True
                assert any(m["state"] == "Crew Acknowledged" for m in ack_state["active_call"]["milestones"])

                s.post(
                    f"{url}/api/ambulance/action",
                    json={"action": "add_note", "text": "Aspirin 300mg given en route"},
                    headers=amb_h,
                    timeout=5,
                )

                # Hospital updates ED capacity & enforces BOLA isolation across facilities
                assert s.post(
                    f"{url}/api/inbox/capacity",
                    json={"hospital_id": "HOSP-03", "status": "Divert", "ed_beds_free": 0, "icu_beds_free": 0},
                    headers=fhir_h,
                    timeout=5,
                ).status_code == 403

                cap_ok = s.post(
                    f"{url}/api/inbox/capacity",
                    json={"hospital_id": "HOSP-01", "status": "Busy", "ed_beds_free": 2, "icu_beds_free": 1},
                    headers=fhir_h,
                    timeout=5,
                )
                assert cap_ok.status_code == 200
                h1 = next(h for h in cap_ok.json()["map_data"]["hospitals"] if h["hospital_id"] == "HOSP-01")
                assert h1["status"] == "Busy" and h1["ed_beds_free"] == 2 and h1["icu_beds_free"] == 1

                # Cross-facility note injection is blocked (BOLA), target facility note succeeds
                if call["hospital_id"]:
                    hosp_obj = next(h for h in state["hospitals"] if h["hospital_id"] == call["hospital_id"])
                    owner_h = fhir_h if hosp_obj["exchange_facility"] == "demo-fhir" else pdf_h
                    other_h = pdf_h if hosp_obj["exchange_facility"] == "demo-fhir" else fhir_h
                    assert s.post(
                        f"{url}/api/inbox/note",
                        json={"call_id": call["call_id"], "text": "Unauthorized ED message"},
                        headers=other_h,
                        timeout=5,
                    ).status_code == 403
                    assert s.post(
                        f"{url}/api/inbox/note",
                        json={"call_id": call["call_id"], "text": "Cath lab activated bay 2"},
                        headers=owner_h,
                        timeout=5,
                    ).status_code == 200
        finally:
            server.shutdown()
            thread.join()

    # Phase 2: Restart a brand-new RelayServer instance against the same encrypted SQLite DB
    store2 = RelayStore(db_path, key)
    with RelayServer(
        0, store2, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False, production=True,
    ) as server2:
        thread2 = Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            url2 = f"http://127.0.0.1:{server2.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            with requests.Session() as s:
                s.trust_env = False
                restored = s.get(f"{url2}/api/operator/state", headers=op_h, timeout=5).json()["dispatch"]
                assert len(restored["calls"]) == 1
                rcall = restored["calls"][0]
                assert rcall["caller_phone"] == "+919849012345"
                assert rcall["acknowledged"] is True
                assert any("Cath lab activated" in n["text"] for n in rcall["notes"])
                rh1 = next(h for h in restored["hospitals"] if h["hospital_id"] == "HOSP-01")
                assert rh1["status"] == "Busy" and rh1["ed_beds_free"] == 2
        finally:
            server2.shutdown()
            thread2.join()


def test_full_scale_911_mpds_webhook_backup_activation_cors_and_provisioning(tmp_path):
    import json
    import secrets
    from threading import Thread
    import requests
    from app.map_services import latlon_to_tile
    from app.transfer_relay import RelayServer, RelayStore
    from app.triage_protocols import evaluate_triage
    from scripts.handover_demo import credentials
    from scripts.provision_cloud import provision

    # 1) MPDS / AMPDS clinical triage escalates non-breathing or severe-bleeding calls automatically
    arrest = evaluate_triage("medical", conscious=False, breathing=False)
    assert arrest["determinant_code"] == "E-01"
    assert arrest["priority"] == "P1 Critical"
    assert "Cardiac Arrest" in arrest["activation_hint"]
    assert any("compressions" in p.lower() for p in arrest["pai_instructions"])

    # 2) Provisioning generates valid AES key, distinct tokens, fleet.json, and TLS cert
    prov_dir = tmp_path / "provisioned"
    env_path = provision(prov_dir, public_host="dispatch.example.local", tls=True)
    assert env_path.is_file()
    fleet_cfg = json.loads((prov_dir / "fleet.json").read_text(encoding="utf-8"))
    assert (prov_dir / "relay-cert.pem").is_file()
    assert (prov_dir / "relay-key.pem").is_file()

    root = tmp_path / "relay_full"
    root.mkdir()
    desktop = tmp_path / "desktop_full"
    desktop.mkdir()
    auth = credentials(root)
    carrier_tok = secrets.token_urlsafe(32)
    store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))

    with RelayServer(
        0,
        store,
        auth["sender"],
        auth["hospitals"],
        ambulance_tokens=auth["ambulances"],
        desktop_data=desktop,
        live_network=False,
        production=True,
        fleet_config=fleet_cfg,
        carrier_token=carrier_tok,
        allowed_origins="https://dispatch.example.local",
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            carrier_h = {"Authorization": f"Bearer {carrier_tok}"}
            fhir_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            pdf_h = {"Authorization": f"Bearer {auth['hospitals']['demo-pdf']}"}

            # Verify latlon_to_tile sanity
            tx, ty = latlon_to_tile(17.4425, 78.3845, 13)
            assert tx > 0 and ty > 0

            with requests.Session() as s:
                s.trust_env = False

                # Strict CORS allowlisting: listed origin echoes explicitly, unlisted origin gets no ACAO
                ok_cors = s.options(
                    f"{url}/api/operator/state",
                    headers={"Origin": "https://dispatch.example.local"},
                    timeout=5,
                )
                assert ok_cors.status_code == 204
                assert ok_cors.headers.get("Access-Control-Allow-Origin") == "https://dispatch.example.local"

                bad_cors = s.options(
                    f"{url}/api/operator/state",
                    headers={"Origin": "https://evil.attacker.test"},
                    timeout=5,
                )
                assert bad_cors.status_code == 204
                assert "Access-Control-Allow-Origin" not in bad_cors.headers

                # Telecom AML / Vehicle eCall Webhook requires carrier or operator token (hospital rejected)
                assert s.post(
                    f"{url}/api/telemetry/webhook",
                    json={"lat": 17.448, "lon": 78.381, "complaint": "Crash"},
                    headers=fhir_h,
                    timeout=5,
                ).status_code == 403

                ecall = s.post(
                    f"{url}/api/telemetry/webhook",
                    json={
                        "caller_phone": "+919900112233",
                        "lat": 17.4486,
                        "lon": 78.3806,
                        "uncertainty_m": 8.5,
                        "location_source": "AML / Vehicle eCall",
                        "triage_protocol": "chest_pain",
                        "complaint": "=CMD|chest pain eCall",
                        "location": "Madhapur Junction",
                        "auto_dispatch": True,
                    },
                    headers=carrier_h,
                    timeout=5,
                )
                assert ecall.status_code == 200
                ec_data = ecall.json()
                call_id = ec_data["call_id"]
                unit_id = ec_data["assigned_unit_id"]
                assert unit_id is not None
                amb_h = {"Authorization": f"Bearer {auth['ambulances'][unit_id]}"}

                # Crew marks Patient Contact and escalates with Backup Request; Operator sends mutual-aid backup unit
                assert s.post(f"{url}/api/ambulance/action", json={"action": "patient_contact"}, headers=amb_h, timeout=5).status_code == 200
                esc = s.post(f"{url}/api/ambulance/action", json={"action": "request_backup"}, headers=amb_h, timeout=5).json()
                assert esc["active_call"]["patient_contact_at"] is not None
                assert esc["active_call"]["escalation_level"] == "ALS Backup Requested"

                backup_op = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "dispatch_backup", "call_id": call_id},
                    headers=op_h,
                    timeout=5,
                ).json()
                call_full = backup_op["dispatch"]["calls"][0]
                assert len(call_full["backup_unit_ids"]) == 1
                assert call_full["determinant_code"] == "D-01"
                assert call_full["pai_instructions"]

                # Target hospital assigns specialty activation & receiving bay (other facility blocked 403)
                hosp_obj = next(h for h in backup_op["dispatch"]["hospitals"] if h["hospital_id"] == call_full["hospital_id"])
                owner_h = fhir_h if hosp_obj["exchange_facility"] == "demo-fhir" else pdf_h
                other_h = pdf_h if hosp_obj["exchange_facility"] == "demo-fhir" else fhir_h

                assert s.post(
                    f"{url}/api/inbox/activation",
                    json={"call_id": call_id, "ed_activation": "Code STEMI", "ed_bay": "Cath Lab 1"},
                    headers=other_h,
                    timeout=5,
                ).status_code == 403

                act_ok = s.post(
                    f"{url}/api/inbox/activation",
                    json={"call_id": call_id, "ed_activation": "Code STEMI", "ed_bay": "Cath Lab 1"},
                    headers=owner_h,
                    timeout=5,
                )
                assert act_ok.status_code == 200
                amb_now = s.get(f"{url}/api/ambulance/state", headers=amb_h, timeout=5).json()
                assert amb_now["active_call"]["ed_activation"] == "Code STEMI"
                assert amb_now["active_call"]["ed_bay"] == "Cath Lab 1"

                # Incident CSV & JSON exports work & neutralize leading formula chars
                csv_resp = s.get(f"{url}/api/operator/incidents.csv", headers=op_h, timeout=5)
                assert csv_resp.status_code == 200
                assert "'=CMD|chest pain eCall" in csv_resp.text
                json_resp = s.get(f"{url}/api/operator/incidents.json", headers=op_h, timeout=5).json()
                assert json_resp["sla"]["active_calls"] == 1
                assert len(json_resp["incidents"]) == 1

                # Clearing call returns both primary unit and backup unit back to Available
                cleared = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "clear_call", "call_id": call_id},
                    headers=op_h,
                    timeout=5,
                ).json()["dispatch"]["ambulances"]
                backup_id = call_full["backup_unit_ids"][0]
                assert next(u for u in cleared if u["unit_id"] == unit_id)["status"] == "Available"
                assert next(u for u in cleared if u["unit_id"] == backup_id)["status"] == "Available"
        finally:
            server.shutdown()
            thread.join()


def test_oos_recall_merge_divert_warning_and_remote_ambulance_env_token(tmp_path, monkeypatch):
    import secrets
    from threading import Thread
    import requests
    from PySide6.QtWidgets import QApplication
    from app.dispatch_ui import AmbulanceDispatchWidget
    from app.transfer_relay import RelayServer, RelayStore
    from scripts.handover_demo import credentials

    root = tmp_path / "relay_ops"
    root.mkdir()
    desktop = tmp_path / "desktop_ops"
    desktop.mkdir()
    auth = credentials(root)
    store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))

    with RelayServer(
        0, store, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False, production=True,
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            fhir_h = {"Authorization": f"Bearer {auth['hospitals']['demo-fhir']}"}
            pdf_h = {"Authorization": f"Bearer {auth['hospitals']['demo-pdf']}"}
            als101_h = {"Authorization": f"Bearer {auth['ambulances']['ALS-101']}"}

            with requests.Session() as s:
                s.trust_env = False

                # 1) Unit sets itself Out of Service and then returns to Available via Operator
                oos = s.post(f"{url}/api/ambulance/action", json={"action": "toggle_oos"}, headers=als101_h, timeout=5)
                assert oos.status_code == 200 and oos.json()["unit"]["status"] == "Out of Service"
                ret = s.post(
                    f"{url}/api/operator/dispatch",
                    json={"action": "toggle_unit_oos", "unit_id": "ALS-101", "out_of_service": False},
                    headers=op_h,
                    timeout=5,
                )
                assert ret.status_code == 200
                assert next(u for u in ret.json()["dispatch"]["ambulances"] if u["unit_id"] == "ALS-101")["status"] == "Available"

                # 2) Two callers report same crash -> merge duplicate cleanly
                c1 = s.post(f"{url}/api/operator/dispatch", json={
                    "action": "create_call", "caller_phone": "+911111", "complaint": "Highway MVA", "location": "NH-65",
                    "auto_dispatch": True,
                }, headers=op_h, timeout=5).json()["dispatch"]["calls"][0]
                c2 = s.post(f"{url}/api/operator/dispatch", json={
                    "action": "create_call", "caller_phone": "+922222", "complaint": "2nd caller NH-65", "location": "NH-65",
                }, headers=op_h, timeout=5).json()["dispatch"]["calls"][0]

                merged = s.post(f"{url}/api/operator/dispatch", json={
                    "action": "merge_calls", "primary_call_id": c1["call_id"], "duplicate_call_id": c2["call_id"],
                }, headers=op_h, timeout=5).json()["dispatch"]
                assert sum(c["status"] != "Cleared" for c in merged["calls"]) == 1
                prim = next(c for c in merged["calls"] if c["call_id"] == c1["call_id"])
                assert any("+922222" in n["text"] for n in prim["notes"])

                # 3) Backup unit clears independently without closing primary unit's call
                b_res = s.post(f"{url}/api/operator/dispatch", json={"action": "dispatch_backup", "call_id": c1["call_id"]}, headers=op_h, timeout=5).json()
                b_call = next(c for c in b_res["dispatch"]["calls"] if c["call_id"] == c1["call_id"])
                backup_uid = b_call["backup_unit_ids"][0]
                backup_h = {"Authorization": f"Bearer {auth['ambulances'][backup_uid]}"}
                assert s.post(f"{url}/api/ambulance/action", json={"action": "arrived_hospital"}, headers=backup_h, timeout=5).status_code == 200
                op_mid = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5).json()["dispatch"]
                assert next(c for c in op_mid["calls"] if c["call_id"] == c1["call_id"])["status"] == "Dispatched"

                # 4) Divert alert automatically attaches warning milestone & note to active call targeting diverted ED
                hosp_id = prim["hospital_id"]
                hosp_obj = next(h for h in merged["hospitals"] if h["hospital_id"] == hosp_id)
                owner_h = fhir_h if hosp_obj["exchange_facility"] == "demo-fhir" else pdf_h
                s.post(f"{url}/api/inbox/capacity", json={"hospital_id": hosp_id, "status": "Divert"}, headers=owner_h, timeout=5)
                after_div = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5).json()["dispatch"]
                call_div = next(c for c in after_div["calls"] if c["call_id"] == c1["call_id"])
                assert any(m["state"] == "ED Divert Alert" for m in call_div["milestones"])

                # 5) Recall unit returns primary unit to Available and requeues incident
                recalled = s.post(f"{url}/api/operator/dispatch", json={
                    "action": "recall_unit", "call_id": c1["call_id"],
                }, headers=op_h, timeout=5).json()["dispatch"]
                assert next(c for c in recalled["calls"] if c["call_id"] == c1["call_id"])["status"] == "Queued"
                assert next(u for u in recalled["ambulances"] if u["unit_id"] == c1["assigned_unit_id"])["status"] == "Available"

            # 6) Remote cloud ambulance tablet resolves SECVERSE_UNIT_ID + SECVERSE_AMBULANCE_TOKEN on non-loopback HTTPS URL
            remote_tok = secrets.token_urlsafe(32)
            monkeypatch.delenv("SECVERSE_LOCAL_RELAY_CREDENTIALS", raising=False)
            monkeypatch.setenv("SECVERSE_UNIT_ID", "ALS-104")
            monkeypatch.setenv("SECVERSE_AMBULANCE_TOKEN", remote_tok)
            app = QApplication.instance() or QApplication([])
            w = AmbulanceDispatchWidget(None, desktop, ("https://dispatch.example.org", ""))
            try:
                assert w.unit_id == "ALS-104"
                assert w.amb_tokens.get("ALS-104") == remote_tok
                w.set_configuration(("https://dispatch.example.org", ""))
                assert w.amb_tokens.get("ALS-104") == remote_tok
            finally:
                w.shutdown()
        finally:
            server.shutdown()
            thread.join()


def test_clean_manual_startup_discards_stale_demo_simulation(tmp_path):
    from threading import Thread
    import requests
    from app.dispatch import DispatchCenter
    from app.transfer_relay import RelayServer, RelayStore
    from scripts.handover_demo import credentials

    root = tmp_path / "relay_stale"
    root.mkdir()
    desktop = tmp_path / "desktop_stale"
    desktop.mkdir()
    auth = credentials(root)
    db_path = root / "relay.sqlite3"
    key = bytes.fromhex(auth["key"])

    # Simulate an old demo session that saved production_mode=False with pre-assigned fake calls
    store_old = RelayStore(db_path, key)
    store_old.save_dispatch_state(DispatchCenter.demo().to_dict())

    # Clean app startup (production=True) MUST discard simulated fake assignments and keep all units on Standby
    store_clean = RelayStore(db_path, key)
    with RelayServer(
        0, store_clean, auth["sender"], auth["hospitals"],
        ambulance_tokens=auth["ambulances"], desktop_data=desktop, live_network=False, production=True,
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            op_h = {"Authorization": f"Bearer {auth['sender']}"}
            with requests.Session() as s:
                s.trust_env = False
                assert s.get(f"{url}/favicon.ico", timeout=5).status_code == 200
                st = s.get(f"{url}/api/operator/state", headers=op_h, timeout=5).json()["dispatch"]
                assert st["calls"] == []
                assert all(u["status"] == "Available" and u["assigned_call_id"] is None for u in st["ambulances"])
        finally:
            server.shutdown()
            thread.join()


def test_webapp_hidden_css_and_gmaps_ambulance_simulation(tmp_path):
    from dataclasses import asdict
    from pathlib import Path
    from PySide6.QtWidgets import QApplication
    from app.dispatch import DispatchCenter
    from app.dispatch_ui import AmbulanceDispatchWidget

    css_text = (Path(__file__).resolve().parents[1] / "app" / "hospital_inbox.css").read_text(encoding="utf-8")
    assert "[hidden] { display: none !important; }" in css_text
    html_text = (Path(__file__).resolve().parents[1] / "app" / "hospital_inbox.html").read_text(encoding="utf-8")
    assert "style=" not in html_text

    import shutil
    import subprocess
    if node_bin := shutil.which("node"):
        js_path = (Path(__file__).resolve().parents[1] / "app" / "hospital_inbox.js").as_posix()
        probe = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({js_path!r}, 'utf8');
for (const pathname of ['/', '/operator', '/hospital', '/ambulance']) {{
  const nodes = new Map();
  const listeners = new Map();
  const makeNode = (sel) => {{
    if (!nodes.has(sel)) {{
      listeners.set(sel, {{}});
      nodes.set(sel, {{
        sel, hidden: false, textContent: '', value: '', options: [],
        dataset: {{ filter: 'all' }},
        classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }},
        addEventListener(ev, fn) {{ (listeners.get(sel)[ev] ||= []).push(fn); }},
        getContext() {{ return {{}}; }},
        querySelector: makeNode, querySelectorAll() {{ return []; }},
        append() {{}}, replaceChildren() {{}},
      }});
    }}
    return nodes.get(sel);
  }};
  const ctx = {{
    window: {{ location: {{ pathname }}, open() {{}}, addEventListener() {{}}, AudioContext: null, webkitAudioContext: null }},
    document: {{ querySelector: makeNode, querySelectorAll: () => [makeNode('.tab')], createElement: () => makeNode('new'), addEventListener() {{}} }},
    navigator: {{}}, sessionStorage: {{ getItem: () => null, setItem() {{}}, removeItem() {{}} }},
    setInterval: () => 1, clearInterval() {{}},
    fetch: () => Promise.resolve({{ ok: true, json: () => ({{}}) }}),
    AbortSignal: {{ timeout: () => ({{}}) }},
    console, Set, Map, Math, Number, JSON, Object, Array, Date, Error, Promise,
  }};
  vm.runInNewContext(code, ctx, {{ filename: 'hospital_inbox.js' }});
  if (!(listeners.get('#signin').submit && listeners.get('#signin').submit.length)) throw new Error('missing submit handler');
  if (pathname === '/' && nodes.get('#portal-launcher').hidden) throw new Error('launcher hidden on /');
  if (pathname !== '/' && (!nodes.get('#portal-launcher').hidden || nodes.get('#signin').hidden)) throw new Error('chrome wrong on ' + pathname);
}}
"""
        res = subprocess.run([node_bin, "-e", probe], capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr or res.stdout

    app = QApplication.instance() or QApplication([])
    assert app
    center = DispatchCenter.demo()
    # Pick a call and dispatch nearest unit so active call and route geometry exist
    call = center.add_incoming_call()
    result = center.dispatch_nearest(call.call_id)
    assert result is not None
    unit, hospital = result
    widget = AmbulanceDispatchWidget(None, tmp_path, None)
    try:
        widget.unit_id = unit.unit_id
        state = {
            "unit": asdict(unit),
            "active_call": asdict(call),
            "target_hospital": asdict(hospital),
            "navigation": center.navigation_summary(unit.unit_id),
            "all_ambulances": [asdict(u) for u in center.ambulances],
            "hospitals": [asdict(h) for h in center.hospitals],
        }
        widget.current_state = state
        widget._render_state(state, online=False, pending_c=0, pending_a=0)

        widget.navigate_to_scene()
        assert widget.sim_target == "scene"
        assert "TO SCENE" in widget.nav_leg_label.text()

        assert widget.start_navigation_simulation("scene") is True
        start_idx = widget.sim_index
        widget._sim_step()
        assert widget.sim_index > start_idx

        widget.navigate_to_hospital()
        assert widget.sim_target == "hospital"
        assert "TO HOSPITAL" in widget.nav_leg_label.text()
        assert widget.start_navigation_simulation("hospital") is True
        hosp_start_idx = widget.sim_index
        widget._sim_step()
        assert widget.sim_index > hosp_start_idx
        widget.stop_simulation()
    finally:
        widget.shutdown()
        widget.close()
