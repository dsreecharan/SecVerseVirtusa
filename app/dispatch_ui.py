from __future__ import annotations

import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QPointF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from app.ambulance_sync import OfflineSyncOutbox
from app.audio.models import play_chime
from app.dispatch import bearing_degrees, cardinal_direction, eta_minutes, haversine_km
from app.handover_transfer import local_ambulance_tokens, local_hospital_tokens
from app.map_services import TILE_SIZE, TILE_STYLES, TileCache, latlon_to_world_px
from app.ui_components import card, label


def interpolate_route(points: list[tuple[float, float]], min_steps: int = 24) -> list[tuple[float, float]]:
    """Expand sparse waypoints into a smooth driving polyline for live simulation."""
    if len(points) < 2:
        return list(points)
    total = sum(haversine_km(a[0], a[1], b[0], b[1]) for a, b in zip(points, points[1:]))
    if total <= 0.005:
        return list(points)
    dense: list[tuple[float, float]] = [points[0]]
    seg_count = len(points) - 1
    per_seg = max(1, math.ceil(min_steps / max(1, seg_count)))
    for a, b in zip(points, points[1:]):
        dist = haversine_km(a[0], a[1], b[0], b[1])
        steps = max(per_seg, int(math.ceil(dist / 0.04)))
        for idx in range(1, steps + 1):
            t = idx / steps
            dense.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return dense


class MiniNavMapWidget(QWidget):
    """Google Maps-style offline-first QPainter driving map with rotated vehicle chevron."""

    tile_ready = Signal()

    def __init__(self, tile_dir: Path):
        super().__init__()
        self.setMinimumHeight(340)
        self.cache = TileCache(tile_dir)
        self.style = "street"
        self.zoom = 14
        self.online = False
        self.state: dict | None = None
        self.preview_route: list[tuple[float, float]] = []
        self._pix_cache: dict[tuple[str, int, int, int], QPixmap] = {}
        self._pending_tiles: set[tuple[str, int, int, int]] = set()
        self._tile_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="amb-tile")
        self.tile_ready.connect(self.update)

    def set_state(self, state: dict | None, *, online: bool, preview_route: list[tuple[float, float]] | None = None) -> None:
        self.state = state
        self.online = online
        if preview_route is not None:
            self.preview_route = list(preview_route)
        self.update()

    def set_style(self, style: str) -> None:
        if style in TILE_STYLES and style != self.style:
            self.style = style
            self.update()

    def _request_tile(self, style: str, z: int, x: int, y: int) -> None:
        key = (style, z, x, y)
        if not self.online or key in self._pending_tiles:
            return
        self._pending_tiles.add(key)

        def _fetch():
            try:
                raw = self.cache.fetch_tile(style, z, x, y)
                if raw:
                    self.tile_ready.emit()
            finally:
                self._pending_tiles.discard(key)

        self._tile_pool.submit(_fetch)

    def _tile_pixmap(self, z: int, x: int, y: int) -> QPixmap | None:
        key = (self.style, z, x, y)
        if key in self._pix_cache:
            return self._pix_cache[key]
        raw = self.cache.get_cached(self.style, z, x, y)
        if not raw:
            self._request_tile(self.style, z, x, y)
            return None
        pix = QPixmap()
        if pix.loadFromData(raw):
            self._pix_cache[key] = pix
            return pix
        return None

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor("#0c192b"))

        state = self.state or {}
        unit = state.get("unit") or {}
        call = state.get("active_call")
        hosp = state.get("target_hospital")
        nav = state.get("navigation") or {}
        center = state.get("center") or [17.4425, 78.3845]
        c_lat = float(unit.get("lat", center[0]))
        c_lon = float(unit.get("lon", center[1]))

        cx, cy = latlon_to_world_px(c_lat, c_lon, self.zoom)
        left, top = cx - w / 2.0, cy - h / 2.0
        max_tiles = 1 << self.zoom
        x0 = int(left // TILE_SIZE)
        x1 = int((left + w) // TILE_SIZE)
        y0 = max(0, int(top // TILE_SIZE))
        y1 = min(max_tiles - 1, int((top + h) // TILE_SIZE))

        grid_pen = QPen(QColor(125, 211, 252, 35), 1)
        for ty in range(y0, y1 + 1):
            for tx in range(x0, x1 + 1):
                wx = ((tx % max_tiles) + max_tiles) % max_tiles
                px = int(round(tx * TILE_SIZE - left))
                py = int(round(ty * TILE_SIZE - top))
                pix = self._tile_pixmap(self.zoom, wx, ty)
                if pix is not None:
                    painter.drawPixmap(px, py, TILE_SIZE, TILE_SIZE, pix)
                else:
                    painter.setPen(grid_pen)
                    painter.drawRect(px, py, TILE_SIZE, TILE_SIZE)

        def to_xy(lat: float, lon: float) -> QPointF:
            px, py = latlon_to_world_px(float(lat), float(lon), self.zoom)
            return QPointF(px - left, py - top)

        if len(self.preview_route) >= 2:
            painter.setPen(QPen(QColor("#93c5fd"), 3.0, Qt.PenStyle.DashLine, Qt.PenCapStyle.RoundCap))
            qpts = [to_xy(p[0], p[1]) for p in self.preview_route]
            for a, b in zip(qpts, qpts[1:]):
                painter.drawLine(a, b)

        active_pts = nav.get("route_points") or unit.get("route_points") or []
        if len(active_pts) >= 2:
            qpts = [to_xy(p[0], p[1]) for p in active_pts]
            painter.setPen(QPen(QColor("#1e3a8a"), 8.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            for a, b in zip(qpts, qpts[1:]):
                painter.drawLine(a, b)
            painter.setPen(QPen(QColor("#38bdf8"), 4.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            for a, b in zip(qpts, qpts[1:]):
                painter.drawLine(a, b)

        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        hospitals = state.get("hospitals") or ([hosp] if hosp else [])
        for h_item in hospitals:
            if h_item and h_item.get("lat") is not None:
                hp = to_xy(h_item["lat"], h_item["lon"])
                is_target = bool(hosp and h_item.get("hospital_id") == hosp.get("hospital_id"))
                fill = "#7a2c38" if h_item.get("status") == "Divert" else ("#1d4ed8" if is_target else "#0f3460")
                painter.setBrush(QColor(fill))
                painter.setPen(QPen(QColor("#ffffff"), 2 if is_target else 1.5))
                painter.drawRoundedRect(hp.x() - 10, hp.y() - 10, 20, 20, 4, 4)
                painter.drawText(int(hp.x() - 4), int(hp.y() + 4), "H")
                if is_target or len(hospitals) <= 6:
                    painter.fillRect(int(hp.x() + 13), int(hp.y() - 9), 185, 18, QColor(7, 19, 38, 215))
                    painter.setPen(QColor("#e6f2fa"))
                    painter.drawText(int(hp.x() + 17), int(hp.y() + 4), str(h_item.get("name", "Hospital"))[:26])

        if call and call.get("lat") is not None:
            cp = to_xy(call["lat"], call["lon"])
            color = "#ff4d5a" if call.get("priority") == "P1 Critical" else "#f5a623"
            painter.setBrush(QColor(color))
            painter.setPen(QPen(QColor("#ffffff"), 2.5))
            painter.drawEllipse(cp, 9.5, 9.5)
            lbl = f"{call.get('call_id', 'CALL')} · {call.get('location', 'Scene')}"[:28]
            painter.fillRect(int(cp.x() + 12), int(cp.y() - 9), 185, 18, QColor(7, 19, 38, 220))
            painter.setPen(QColor("#fecaca"))
            painter.drawText(int(cp.x() + 16), int(cp.y() + 4), lbl)

        if unit and unit.get("lat") is not None:
            up = to_xy(unit["lat"], unit["lon"])
            heading = float(unit.get("heading_deg") or nav.get("bearing_deg") or 0.0)
            painter.setBrush(QColor(56, 189, 248, 55))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(up, 19.0, 19.0)

            painter.save()
            painter.translate(up)
            painter.rotate(heading)
            chevron = QPolygonF([
                QPointF(0, -12),
                QPointF(9, 10),
                QPointF(0, 5),
                QPointF(-9, 10),
            ])
            painter.setBrush(QColor("#38bdf8"))
            painter.setPen(QPen(QColor("#ffffff"), 2.0))
            painter.drawPolygon(chevron)
            painter.restore()

            painter.fillRect(int(up.x() + 14), int(up.y() - 9), 76, 18, QColor(7, 19, 38, 230))
            painter.setPen(QColor("#bae6fd"))
            painter.drawText(int(up.x() + 18), int(up.y() + 4), str(unit.get("unit_id", "EMS")))

        dist = nav.get("distance_km")
        eta = nav.get("eta_min")
        speed = int(round(float(unit.get("speed_kmh") or 0)))
        direction = nav.get("direction", "N")
        hud = f"Zoom {self.zoom} · {speed} km/h · Heading {direction}"
        if dist is not None and float(dist) > 0:
            hud += f" · {float(dist):.2f} km left"
        if eta is not None:
            hud += f" · ETA {eta} min"
        painter.fillRect(0, h - 24, w, 24, QColor(7, 19, 38, 220))
        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(10, h - 7, hud)

    def shutdown(self) -> None:
        self._tile_pool.shutdown(wait=False, cancel_futures=True)


class AmbulanceDispatchWidget(QWidget):
    """Windows Ambulance Active Call & Google Maps-style Live / Simulated Navigation view."""

    assignment_alert = Signal(dict)
    sync_status_changed = Signal(str, bool)

    def __init__(self, parent, data: Path, configuration: tuple[str, str] | None):
        super().__init__(parent)
        self.data = data
        self.relay_url = configuration[0] if configuration else ""
        self.operator_token = configuration[1] if configuration else ""
        self.amb_tokens = self._resolve_ambulance_tokens(configuration)
        self.hosp_tokens = local_hospital_tokens(configuration) if configuration else {}
        env_uid = os.environ.get("SECVERSE_UNIT_ID", "").strip()
        self.unit_id = env_uid if env_uid in self.amb_tokens else next(iter(self.amb_tokens), env_uid or "ALS-101")
        self.outbox = OfflineSyncOutbox(data)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="amb-sync")
        self.future = None
        self.siren_muted = False
        self.last_alerted_call: str | None = None
        self.current_state: dict | None = None
        self._style_locked_by_user = False

        self.simulating = False
        self.sim_target = "scene"
        self.sim_waypoints: list[tuple[float, float]] = []
        self.sim_index = 0
        self._sim_sync_counter = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        top_card, top_layout = card()
        hdr = QHBoxLayout()
        hdr.addWidget(label("Active Call & Unit Status", "Section"), 1)
        self.sync_pill = label("Initializing sync…", "Badge")
        hdr.addWidget(self.sync_pill)
        top_layout.addLayout(hdr)

        cfg_row = QHBoxLayout()
        cfg_row.addWidget(label("Unit", "Caption"))
        self.unit_combo = QComboBox()
        for uid in (list(self.amb_tokens) or ["ALS-101", "ALS-104", "BLS-202", "CCT-305", "ALS-118"]):
            self.unit_combo.addItem(uid, uid)
        idx_u = self.unit_combo.findData(self.unit_id)
        if idx_u >= 0:
            self.unit_combo.setCurrentIndex(idx_u)
        self.unit_combo.currentIndexChanged.connect(self._on_unit_changed)
        cfg_row.addWidget(self.unit_combo)

        cfg_row.addWidget(label("Map", "Caption"))
        self.layer_combo = QComboBox()
        for style_key, (style_title, _) in TILE_STYLES.items():
            self.layer_combo.addItem(style_title, style_key)
        self.layer_combo.currentIndexChanged.connect(self._on_layer_changed)
        cfg_row.addWidget(self.layer_combo)

        self.offline_toggle = QCheckBox("Offline mode")
        self.offline_toggle.toggled.connect(lambda _: self.trigger_sync())
        cfg_row.addWidget(self.offline_toggle, 1)

        self.sync_btn = self._btn("Sync now", self.trigger_sync)
        self.mute_btn = self._btn("Silence alert", self.silence_alert)
        cfg_row.addWidget(self.sync_btn)
        cfg_row.addWidget(self.mute_btn)
        top_layout.addLayout(cfg_row)

        self.call_details = label("No active call assigned — assign a unit in the Operator Web App.", "Caption")
        top_layout.addWidget(self.call_details)
        root.addWidget(top_card)

        nav_card, nav_layout = card("HeroNotice")
        self.nav_leg_label = label("STANDBY · READY FOR DISPATCH", "Badge")
        self.nav_headline = label("Awaiting active emergency call", "Title")
        self.nav_sub = label("Turn-by-turn directions to the incident scene and receiving hospital appear here.", "Caption")
        self.nav_next_step = label("Next step: Standby at station patrol.", "Caption")
        nav_layout.addWidget(self.nav_leg_label)
        nav_layout.addWidget(self.nav_headline)
        nav_layout.addWidget(self.nav_sub)
        nav_layout.addWidget(self.nav_next_step)

        nav_btn_row = QHBoxLayout()
        self.nav_scene_btn = self._btn("Navigate to Scene", self.navigate_to_scene, primary=True)
        self.nav_hospital_btn = self._btn("Navigate to Hospital", self.navigate_to_hospital, primary=True)
        self.sim_drive_btn = self._btn("Simulate Drive", self.toggle_simulation, primary=True)
        self.sim_speed_combo = QComboBox()
        for label_txt, mult in (("1x", 1), ("2x", 2), ("4x", 4)):
            self.sim_speed_combo.addItem(label_txt, mult)
        self.ack_btn = self._btn("Acknowledge", lambda: self.crew_action("acknowledge"))
        self.arrived_btn = self._btn("Arrived on scene", lambda: self.crew_action("arrived_scene"))
        self.contact_btn = self._btn("Patient contact", lambda: self.crew_action("patient_contact"))
        self.complete_btn = self._btn("Complete / Clear", lambda: self.crew_action("arrived_hospital"))
        for b in (self.nav_scene_btn, self.nav_hospital_btn, self.sim_drive_btn, self.sim_speed_combo,
                  self.ack_btn, self.arrived_btn, self.contact_btn, self.complete_btn):
            nav_btn_row.addWidget(b)
        nav_btn_row.addStretch()
        nav_layout.addLayout(nav_btn_row)

        mdt_row = QHBoxLayout()
        mdt_row.addWidget(label("Hospital", "Caption"))
        self.hosp_combo = QComboBox()
        mdt_row.addWidget(self.hosp_combo, 1)
        self.set_hosp_btn = self._btn("Set ED", self._set_destination_hospital)
        mdt_row.addWidget(self.set_hosp_btn)
        self.backup_btn = self._btn("Request ALS backup", lambda: self.crew_action("request_backup"))
        self.oos_btn = self._btn("Set OOS", lambda: self.crew_action("toggle_oos"))
        self.zoom_in_btn = self._btn("Zoom +", lambda: self._zoom(1))
        self.zoom_out_btn = self._btn("Zoom −", lambda: self._zoom(-1))
        for b in (self.backup_btn, self.oos_btn, self.zoom_in_btn, self.zoom_out_btn):
            mdt_row.addWidget(b)
        nav_layout.addLayout(mdt_row)

        note_row = QHBoxLayout()
        self.note_input = QLineEdit()
        self.note_input.setPlaceholderText("Radio / CAD update to Operator & receiving Hospital ED…")
        self.note_input.setMaxLength(240)
        self.note_send_btn = self._btn("Send radio note", self._send_radio_note)
        note_row.addWidget(self.note_input, 1)
        note_row.addWidget(self.note_send_btn)
        nav_layout.addLayout(note_row)
        root.addWidget(nav_card)

        map_card, map_layout = card()
        self.map_widget = MiniNavMapWidget(data / "map_tiles")
        map_layout.addWidget(self.map_widget)
        root.addWidget(map_card)
        root.addStretch()

        self.poller = QTimer(self)
        self.poller.timeout.connect(self._check_future)
        self.auto_timer = QTimer(self)
        self.auto_timer.timeout.connect(self.trigger_sync)
        self.auto_timer.start(1500)
        self.sim_timer = QTimer(self)
        self.sim_timer.timeout.connect(self._sim_step)
        self._load_initial_cache()

    @staticmethod
    def _btn(text: str, cb, *, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        if primary:
            b.setObjectName("Primary")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(cb)
        return b

    @staticmethod
    def _resolve_ambulance_tokens(configuration: tuple[str, str] | None) -> dict[str, str]:
        tokens = local_ambulance_tokens(configuration) if configuration else {}
        env_tok = os.environ.get("SECVERSE_AMBULANCE_TOKEN", "").strip()
        env_uid = os.environ.get("SECVERSE_UNIT_ID", "").strip() or "ALS-101"
        if env_tok and env_uid not in tokens:
            tokens = {**tokens, env_uid: env_tok}
        return tokens

    def _on_layer_changed(self) -> None:
        style = self.layer_combo.currentData()
        if style:
            self._style_locked_by_user = True
            self.map_widget.set_style(str(style))

    def _zoom(self, delta: int) -> None:
        self.map_widget.zoom = max(10, min(17, self.map_widget.zoom + delta))
        self.map_widget.update()

    def _on_unit_changed(self) -> None:
        uid = self.unit_combo.currentData()
        if uid:
            self.stop_simulation()
            self.unit_id = str(uid)
            self.last_alerted_call = None
            self._load_initial_cache()
            self.trigger_sync()

    def silence_alert(self) -> None:
        self.siren_muted = True
        self.mute_btn.setText("Alert silenced")
        if (self.current_state or {}).get("active_call"):
            self.crew_action("acknowledge")

    def _set_destination_hospital(self) -> None:
        hid = self.hosp_combo.currentData()
        if hid:
            self.crew_action("set_hospital", {"hospital_id": str(hid)})

    def _send_radio_note(self) -> None:
        txt = self.note_input.text().strip()
        if txt:
            self.crew_action("add_note", {"text": txt})
            self.note_input.clear()

    def _active_leg_waypoints(self, target: str) -> tuple[list[tuple[float, float]], str]:
        state = self.current_state or {}
        unit = state.get("unit") or {}
        call = state.get("active_call")
        hosp = state.get("target_hospital")
        nav = state.get("navigation") or {}
        u_pt = (float(unit["lat"]), float(unit["lon"])) if unit.get("lat") is not None else None
        if not u_pt:
            return [], ""
        if target == "scene" and call and call.get("lat") is not None:
            c_pt = (float(call["lat"]), float(call["lon"]))
            pts = [tuple(p) for p in (nav.get("route_points") or [])] if nav.get("leg") == "To Scene" else []
            if len(pts) < 2:
                pts = [u_pt, c_pt]
            return interpolate_route(pts), str(call.get("location") or call.get("call_id"))
        if target == "hospital" and hosp and hosp.get("lat") is not None:
            h_pt = (float(hosp["lat"]), float(hosp["lon"]))
            raw_h = unit.get("hospital_route_points") or (nav.get("route_points") if nav.get("leg") == "To Hospital" else [])
            pts = [tuple(p) for p in (raw_h or [])]
            if len(pts) < 2:
                pts = [u_pt, h_pt]
            elif haversine_km(u_pt[0], u_pt[1], pts[0][0], pts[0][1]) > 0.15:
                pts = [u_pt, *pts]
            return interpolate_route(pts), str(hosp.get("name") or "Hospital ED")
        return [], ""

    def navigate_to_scene(self) -> None:
        """Select To-Scene GMaps route & preview without altering active call status."""
        if not (self.current_state or {}).get("active_call"):
            return
        self.stop_simulation()
        self.sim_target = "scene"
        pts, target_name = self._active_leg_waypoints("scene")
        if len(pts) >= 2:
            dist = sum(haversine_km(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]))
            brg = round(bearing_degrees(pts[0][0], pts[0][1], pts[-1][0], pts[-1][1]), 1)
            compass = cardinal_direction(brg)
            eta = eta_minutes(dist, 54.0)
            self.nav_leg_label.setText(f"{self.unit_id} · GMAPS ROUTE · TO SCENE")
            self.nav_headline.setText(f"Head {compass} ({dist:.2f} km) -> {target_name}")
            self.nav_next_step.setText(f"Route loaded ({len(pts)} waypoints) · Click Simulate Drive to run turn-by-turn ({eta} min).")
            state = dict(self.current_state or {})
            state["navigation"] = {
                **(state.get("navigation") or {}),
                "leg": "To Scene",
                "distance_km": round(dist, 2),
                "eta_min": eta,
                "bearing_deg": brg,
                "direction": compass,
                "route_points": [[p[0], p[1]] for p in pts],
            }
            self.current_state = state
            self.map_widget.set_state(state, online=not self.offline_toggle.isChecked())

    def navigate_to_hospital(self) -> None:
        """Begin transport / focus To-Hospital GMaps route toward selected ED."""
        state = self.current_state or {}
        if not state.get("active_call"):
            return
        self.stop_simulation()
        self.sim_target = "hospital"
        hid = self.hosp_combo.currentData()
        unit = state.get("unit") or {}
        if unit.get("status") != "Transporting":
            self.crew_action("begin_transport", {"hospital_id": str(hid)} if hid else None)
        pts, target_name = self._active_leg_waypoints("hospital")
        if len(pts) >= 2:
            dist = sum(haversine_km(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:]))
            brg = round(bearing_degrees(pts[0][0], pts[0][1], pts[-1][0], pts[-1][1]), 1)
            compass = cardinal_direction(brg)
            eta = eta_minutes(dist, 54.0)
            self.nav_leg_label.setText(f"{self.unit_id} · GMAPS ROUTE · TO HOSPITAL")
            self.nav_headline.setText(f"Transport {compass} ({dist:.2f} km) -> {target_name}")
            self.nav_next_step.setText(f"Hospital route ready ({len(pts)} waypoints) · Click Simulate Drive to drive to ED ({eta} min).")
            st = dict(self.current_state or {})
            st["navigation"] = {
                **(st.get("navigation") or {}),
                "leg": "To Hospital",
                "distance_km": round(dist, 2),
                "eta_min": eta,
                "bearing_deg": brg,
                "direction": compass,
                "route_points": [[p[0], p[1]] for p in pts],
            }
            self.current_state = st
            self.map_widget.set_state(st, online=not self.offline_toggle.isChecked())

    def start_navigation_simulation(self, target: str | None = None) -> bool:
        """Start step-by-step Google Maps-style turn-by-turn drive simulation."""
        state = self.current_state or {}
        if not state.get("active_call"):
            return False
        if target in {"scene", "hospital"}:
            self.sim_target = target
        else:
            unit = state.get("unit") or {}
            self.sim_target = "hospital" if unit.get("status") == "Transporting" else "scene"
        if self.sim_target == "hospital" and (state.get("unit") or {}).get("status") != "Transporting":
            self.navigate_to_hospital()
        pts, target_name = self._active_leg_waypoints(self.sim_target)
        if len(pts) < 2:
            return False
        self.sim_waypoints = pts
        self.sim_index = 0
        self.simulating = True
        self._sim_sync_counter = 0
        self.sim_drive_btn.setText("Pause Simulation")
        self.nav_next_step.setText(f"Simulating turn-by-turn GPS drive -> {target_name}…")
        self.sim_timer.start(450)
        return True

    def stop_simulation(self) -> None:
        self.sim_timer.stop()
        self.simulating = False
        if hasattr(self, "sim_drive_btn"):
            self.sim_drive_btn.setText("Simulate Drive")

    def toggle_simulation(self) -> None:
        if self.simulating:
            self.stop_simulation()
        else:
            self.start_navigation_simulation()

    def _sim_step(self) -> None:
        if not self.simulating or not self.current_state or self.sim_index + 1 >= len(self.sim_waypoints):
            target = self.sim_target
            self.stop_simulation()
            if self.current_state and self.current_state.get("active_call"):
                if target == "scene":
                    self.nav_next_step.setText("Arrived at scene — click 'Navigate to Hospital' when ready for transport.")
                    if (self.current_state.get("unit") or {}).get("status") == "En Route":
                        self.crew_action("arrived_scene")
                else:
                    self.nav_next_step.setText("Arrived at receiving Hospital ED — click 'Complete / Clear' after handover.")
            return

        step_inc = int(self.sim_speed_combo.currentData() or 1)
        prev_pt = self.sim_waypoints[self.sim_index]
        self.sim_index = min(len(self.sim_waypoints) - 1, self.sim_index + step_inc)
        cur_pt = self.sim_waypoints[self.sim_index]
        remaining_pts = self.sim_waypoints[self.sim_index:]
        hdg = round(bearing_degrees(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1]), 1) if cur_pt != prev_pt else 0.0
        rem_km = sum(haversine_km(a[0], a[1], b[0], b[1]) for a, b in zip(remaining_pts, remaining_pts[1:]))
        rem_m = int(round(rem_km * 1000))
        dest_pt = self.sim_waypoints[-1]
        compass = cardinal_direction(bearing_degrees(cur_pt[0], cur_pt[1], dest_pt[0], dest_pt[1]))
        eta = eta_minutes(rem_km, 54.0) if rem_km > 0.05 else 0

        st = dict(self.current_state)
        unit = dict(st.get("unit") or {})
        unit.update({"lat": cur_pt[0], "lon": cur_pt[1], "heading_deg": hdg, "speed_kmh": 54})
        st["unit"] = unit
        all_amb = list(st.get("all_ambulances") or [])
        for idx, item in enumerate(all_amb):
            if item.get("unit_id") == self.unit_id:
                all_amb[idx] = {**item, "lat": cur_pt[0], "lon": cur_pt[1], "heading_deg": hdg, "speed_kmh": 54}
        st["all_ambulances"] = all_amb

        call = st.get("active_call") or {}
        hosp = st.get("target_hospital") or {}
        target_label = hosp.get("name", "Hospital ED") if self.sim_target == "hospital" else call.get("location", "Scene")
        nav_inst = (
            f"Arriving at {target_label}" if rem_km <= 0.06
            else (f"Continue {rem_m} m {compass} -> {target_label}" if rem_km < 1.0
                  else f"Proceed {rem_km:.2f} km {compass} -> {target_label}")
        )
        st["navigation"] = {
            **(st.get("navigation") or {}),
            "leg": "To Hospital" if self.sim_target == "hospital" else "To Scene",
            "instruction": nav_inst,
            "distance_km": round(rem_km, 2),
            "eta_min": eta,
            "bearing_deg": hdg,
            "direction": compass,
            "route_points": [[p[0], p[1]] for p in remaining_pts],
        }
        self.current_state = st
        self.nav_headline.setText(nav_inst)
        self.nav_next_step.setText(
            f"Simulating {self.sim_speed_combo.currentText()} · Step {self.sim_index + 1}/{len(self.sim_waypoints)} · "
            f"{rem_m} m remaining · ETA {eta} min"
        )
        self.map_widget.set_state(st, online=not self.offline_toggle.isChecked())

        self._sim_sync_counter += 1
        if (self._sim_sync_counter % 3 == 0 or self.sim_index == len(self.sim_waypoints) - 1) and self.relay_url:
            self.outbox.queue_dispatch_action(
                self.unit_id, "update_location",
                {"lat": cur_pt[0], "lon": cur_pt[1], "speed_kmh": 54.0, "heading_deg": hdg},
            )
            self.trigger_sync()

    def _load_initial_cache(self) -> None:
        last_call, cached = self.outbox.load_cached_dispatch(self.unit_id)
        if last_call:
            self.last_alerted_call = last_call
        if cached:
            self.current_state = cached
            self._render_state(cached, online=False, pending_c=0, pending_a=0)
        else:
            self._render_state(None, online=bool(self.relay_url), pending_c=0, pending_a=0)

    def push_encounter_snapshot(self, record: dict | None) -> None:
        if not record:
            return
        active_call = (self.current_state or {}).get("active_call") or {}
        call_id = active_call.get("call_id")
        if self.outbox.queue_clinical_snapshot(self.unit_id, record, call_id):
            self.trigger_sync()

    def crew_action(self, action: str, data: dict | None = None) -> None:
        self.outbox.queue_dispatch_action(self.unit_id, action, data=data)
        _, cached = self.outbox.load_cached_dispatch(self.unit_id)
        pc, pa = self.outbox.pending_counts(self.unit_id)
        if cached:
            self.current_state = cached
        self._render_state(self.current_state, online=not self.offline_toggle.isChecked(), pending_c=pc, pending_a=pa)
        self.trigger_sync()

    def set_configuration(self, configuration: tuple[str, str] | None) -> None:
        self.relay_url = configuration[0] if configuration else ""
        self.operator_token = configuration[1] if configuration else ""
        self.amb_tokens = self._resolve_ambulance_tokens(configuration)
        self.hosp_tokens = local_hospital_tokens(configuration) if configuration else {}
        self.trigger_sync()

    def trigger_sync(self) -> None:
        if self.future is not None:
            return
        tok = self.amb_tokens.get(self.unit_id, "")
        offline = self.offline_toggle.isChecked()
        self.future = self.executor.submit(self.outbox.sync, self.relay_url, tok, self.unit_id, offline_override=offline)
        self.poller.start(100)

    def _check_future(self) -> None:
        if self.future is None or not self.future.done():
            return
        self.poller.stop()
        future, self.future = self.future, None
        try:
            res = future.result()
        except Exception as err:
            self.sync_pill.setText(f"Offline · {err}")
            self.sync_status_changed.emit("Offline", False)
            return
        state = res.get("state")
        if state:
            if self.simulating and self.current_state:
                preserved_unit = dict(state.get("unit") or {})
                cur_u = self.current_state.get("unit") or {}
                if cur_u.get("lat") is not None:
                    preserved_unit.update({k: cur_u[k] for k in ("lat", "lon", "heading_deg", "speed_kmh") if k in cur_u})
                state = {**state, "unit": preserved_unit, "navigation": self.current_state.get("navigation", state.get("navigation"))}
            self.current_state = state
            shared_style = state.get("map_style")
            if not self._style_locked_by_user and shared_style in TILE_STYLES:
                idx = self.layer_combo.findData(shared_style)
                if idx >= 0 and self.layer_combo.currentIndex() != idx:
                    self.layer_combo.setCurrentIndex(idx)
                self.map_widget.set_style(shared_style)
        online = bool(res.get("online"))
        pc, pa = int(res.get("pending_clinical", 0)), int(res.get("pending_actions", 0))
        self._render_state(self.current_state, online=online, pending_c=pc, pending_a=pa)
        new_call = res.get("new_call")
        if new_call and new_call.get("call_id") != self.last_alerted_call:
            self.last_alerted_call = new_call["call_id"]
            self.siren_muted = False
            self.mute_btn.setText("Silence alert")
            play_chime("dispatch")
            hosp = (self.current_state or {}).get("target_hospital") or {}
            nav = (self.current_state or {}).get("navigation") or {}
            self.assignment_alert.emit({"call": new_call, "hospital": hosp, "navigation": nav, "unit_id": self.unit_id})

    def _render_state(self, state: dict | None, *, online: bool, pending_c: int, pending_a: int) -> None:
        queued = pending_c + pending_a
        if online:
            pill = f"ONLINE · Synced ({self.unit_id})" if queued == 0 else f"ONLINE · Syncing {queued} queued"
        else:
            pill = f"OFFLINE FIRST · Cached ({queued} queued)"
        self.sync_pill.setText(pill)
        self.sync_status_changed.emit(pill, online)

        unit = (state or {}).get("unit") or {}
        call = (state or {}).get("active_call")
        hosp = (state or {}).get("target_hospital")
        nav = (state or {}).get("navigation") or {}
        preview = []
        if call and hosp and not self.simulating and unit.get("status") in {"En Route", "On Scene"}:
            preview = [(float(call["lat"]), float(call["lon"])), (float(hosp["lat"]), float(hosp["lon"]))]
        self.map_widget.set_state(state, online=online, preview_route=preview)

        status = unit.get("status", "Available")
        leg = nav.get("leg", "Standby")
        self.nav_leg_label.setText(f"{self.unit_id} · {status.upper()} · {leg.upper()}")
        self.nav_headline.setText(nav.get("instruction") or "Awaiting active emergency call")
        eta = nav.get("eta_min")
        dist = nav.get("distance_km")
        hosp_name = hosp.get("name") if hosp else "Pending hospital"
        eta_str = f" · ETA {eta} min ({dist} km)" if eta is not None else ""
        if hosp and hosp.get("status") == "Divert":
            self.nav_sub.setText(f"⚠ ED DIVERT ALERT: {hosp_name} is on Divert — select another open hospital below!")
        elif call:
            self.nav_sub.setText(f"Destination ED: {hosp_name}{eta_str}")
        else:
            self.nav_sub.setText("Standby — open Operator Web App (/operator) in Settings to assign a 112 call.")
        if not self.simulating:
            self.nav_next_step.setText(
                f"Turn-by-turn ready ({nav.get('direction', 'N')}, {nav.get('bearing_deg', 0)}°) — use Navigate to Scene / Hospital or Simulate Drive."
                if call else "Next step: Standby at station patrol."
            )

        prev_hid = self.hosp_combo.currentData()
        hospitals = (state or {}).get("hospitals") or []
        self.hosp_combo.blockSignals(True)
        self.hosp_combo.clear()
        for h_item in hospitals:
            if h_item.get("status") != "Divert":
                self.hosp_combo.addItem(
                    f"{h_item.get('name')} (ED {h_item.get('ed_beds_free', 0)} · {h_item.get('status')})",
                    h_item.get("hospital_id"),
                )
        target_hid = (hosp or {}).get("hospital_id") or prev_hid
        if target_hid:
            idx = self.hosp_combo.findData(target_hid)
            if idx >= 0:
                self.hosp_combo.setCurrentIndex(idx)
        self.hosp_combo.blockSignals(False)

        self.nav_scene_btn.setEnabled(bool(call))
        self.nav_hospital_btn.setEnabled(bool(call))
        self.sim_drive_btn.setEnabled(bool(call))
        self.set_hosp_btn.setEnabled(bool(call and self.hosp_combo.count() > 0))
        self.note_send_btn.setEnabled(bool(call))
        self.oos_btn.setText("Return to service" if status == "Out of Service" else "Set OOS")
        self.oos_btn.setEnabled(status in {"Available", "Out of Service"})

        if call:
            ani = f" · Callback {call.get('caller_phone')}" if call.get("caller_phone") else ""
            ack = " · Crew ACK" if call.get("acknowledged") else " · Awaiting ACK"
            det = f" [{call.get('determinant_code')}]" if call.get("determinant_code") else ""
            ed_bay = " / ".join(p for p in (call.get("ed_activation"), call.get("ed_bay")) if p)
            ed_str = f" · ED: {ed_bay}" if ed_bay else ""
            notes = call.get("notes") or []
            latest_note = f" · Note [{notes[-1]['author']}]: {notes[-1]['text']}" if notes else ""
            self.call_details.setText(
                f"Active Call {call.get('call_id')}{det} ({call.get('priority')}{ack}) · "
                f"{call.get('complaint')} · {call.get('location')}{ani}{ed_str}{latest_note}"
            )
        else:
            self.call_details.setText("No active emergency call assigned. Voice encounter charting remains active offline.")

        self.ack_btn.setEnabled(bool(call and not call.get("acknowledged")))
        self.arrived_btn.setEnabled(bool(call and status == "En Route"))
        self.contact_btn.setEnabled(bool(call and not call.get("patient_contact_at")))
        self.complete_btn.setEnabled(bool(call))
        self.backup_btn.setEnabled(bool(call))

    def shutdown(self) -> None:
        self.sim_timer.stop()
        self.auto_timer.stop()
        self.poller.stop()
        self.map_widget.shutdown()
        self.executor.shutdown(wait=False, cancel_futures=True)


AmbulanceNavigationWidget = AmbulanceDispatchWidget
