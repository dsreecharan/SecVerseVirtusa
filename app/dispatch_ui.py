from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QPointF, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from app.ambulance_sync import OfflineSyncOutbox
from app.audio.models import play_chime
from app.handover_transfer import local_ambulance_tokens, local_hospital_tokens
from app.map_services import TILE_SIZE, TILE_STYLES, TileCache, latlon_to_world_px
from app.ui_components import card, label


class MiniNavMapWidget(QWidget):
    """Offline-first QPainter navigation map using shared cached/live tiles + real-time CAD overlays."""

    tile_ready = Signal()

    def __init__(self, tile_dir: Path):
        super().__init__()
        self.setMinimumHeight(320)
        self.cache = TileCache(tile_dir)
        self.style = "street"
        self.zoom = 13
        self.online = False
        self.state: dict | None = None
        self._pix_cache: dict[tuple[str, int, int, int], QPixmap] = {}
        self._pending_tiles: set[tuple[str, int, int, int]] = set()
        self._tile_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="amb-tile")
        self.tile_ready.connect(self.update)

    def set_state(self, state: dict | None, *, online: bool) -> None:
        self.state = state
        self.online = online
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

        all_ambulances = state.get("all_ambulances") or ([unit] if unit else [])
        for amb in all_ambulances:
            pts = amb.get("route_points") or []
            if len(pts) >= 2:
                is_self = amb.get("unit_id") == unit.get("unit_id")
                pen_color = "#7dd3fc" if (is_self and amb.get("status") == "Transporting") else (
                    "#38bdf8" if is_self else "#3b82f6"
                )
                painter.setPen(QPen(QColor(pen_color), 4.0 if is_self else 2.0,
                                    Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                qpts = [to_xy(p[0], p[1]) for p in pts]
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
                    painter.fillRect(int(hp.x() + 13), int(hp.y() - 9), 175, 18, QColor(7, 19, 38, 215))
                    painter.setPen(QColor("#e6f2fa"))
                    painter.drawText(int(hp.x() + 17), int(hp.y() + 4), str(h_item.get("name", "Hospital"))[:24])

        all_calls = state.get("all_calls") or ([call] if call else [])
        for c_item in all_calls:
            if c_item and c_item.get("lat") is not None:
                cp = to_xy(c_item["lat"], c_item["lon"])
                is_mine = bool(call and c_item.get("call_id") == call.get("call_id"))
                color = "#ff4d5a" if c_item.get("priority") == "P1 Critical" else "#f5a623"
                painter.setBrush(QColor(color))
                painter.setPen(QPen(QColor("#ffffff"), 2.5 if is_mine else 1.2))
                painter.drawEllipse(cp, 9.5 if is_mine else 7.0, 9.5 if is_mine else 7.0)
                lbl = f"{c_item.get('call_id', 'CALL')} · {str(c_item.get('priority', '')).split(' ')[0]}"
                painter.fillRect(int(cp.x() + 12), int(cp.y() - 9), 125, 18, QColor(7, 19, 38, 220))
                painter.setPen(QColor("#fecaca"))
                painter.drawText(int(cp.x() + 16), int(cp.y() + 4), lbl)

        for amb in all_ambulances:
            if amb and amb.get("lat") is not None:
                up = to_xy(amb["lat"], amb["lon"])
                is_self = amb.get("unit_id") == unit.get("unit_id")
                painter.setBrush(QColor("#38bdf8" if is_self else "#60a5fa"))
                painter.setPen(QPen(QColor("#ffffff"), 2.5 if is_self else 1.5))
                painter.drawEllipse(up, 9.5 if is_self else 6.5, 9.5 if is_self else 6.5)
                painter.fillRect(int(up.x() + 12), int(up.y() - 9), 72, 18, QColor(7, 19, 38, 230))
                painter.setPen(QColor("#bae6fd"))
                painter.drawText(int(up.x() + 16), int(up.y() + 4), str(amb.get("unit_id", "EMS")))

    def shutdown(self) -> None:
        self._tile_pool.shutdown(wait=False, cancel_futures=True)


class AmbulanceDispatchWidget(QWidget):
    """Offline-first Windows Ambulance POV with shared live map, 112 sirens, and Web App launchers."""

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

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        top_card, top_layout = card()
        hdr = QHBoxLayout()
        hdr.addWidget(label("Ambulance 112 Dispatch & Navigation", "Section"), 1)
        self.sync_pill = label("Initializing sync…", "Badge")
        hdr.addWidget(self.sync_pill)
        top_layout.addLayout(hdr)

        cfg_row = QHBoxLayout()
        cfg_row.addWidget(label("Assigned unit", "Caption"))
        self.unit_combo = QComboBox()
        for uid in (list(self.amb_tokens) or ["ALS-101", "ALS-104", "BLS-202", "CCT-305", "ALS-118"]):
            self.unit_combo.addItem(uid, uid)
        self.unit_combo.currentIndexChanged.connect(self._on_unit_changed)
        cfg_row.addWidget(self.unit_combo)

        cfg_row.addWidget(label("Map layer", "Caption"))
        self.layer_combo = QComboBox()
        for style_key, (style_title, _) in TILE_STYLES.items():
            self.layer_combo.addItem(style_title, style_key)
        self.layer_combo.currentIndexChanged.connect(self._on_layer_changed)
        cfg_row.addWidget(self.layer_combo)

        self.offline_toggle = QCheckBox("Offline mode (queue locally & sync on reconnect)")
        self.offline_toggle.toggled.connect(lambda _: self.trigger_sync())
        cfg_row.addWidget(self.offline_toggle, 1)

        self.sync_btn = self._btn("Sync now", self.trigger_sync)
        self.mute_btn = self._btn("Silence alert", self.silence_alert)
        cfg_row.addWidget(self.sync_btn)
        cfg_row.addWidget(self.mute_btn)
        top_layout.addLayout(cfg_row)

        launch_row = QHBoxLayout()
        self.open_op_btn = self._btn("Open Operator Web App (/operator)", lambda: self.open_web_app("operator"))
        self.open_hosp_btn = self._btn("Open Hospital Web App (/hospital)", lambda: self.open_web_app("hospital"))
        self.portal_hint = label("Copies the role access token cleanly and launches the matching web portal.", "Caption")
        launch_row.addWidget(self.open_op_btn)
        launch_row.addWidget(self.open_hosp_btn)
        launch_row.addWidget(self.portal_hint, 1)
        top_layout.addLayout(launch_row)
        root.addWidget(top_card)

        nav_card, nav_layout = card("HeroNotice")
        self.nav_leg_label = label("STANDBY · PATROL", "Badge")
        self.nav_headline = label("Awaiting 112 emergency dispatch assignment", "Title")
        self.nav_sub = label("Offline-first cache ready. Local voice charting stays operational with or without connectivity.", "Caption")
        nav_layout.addWidget(self.nav_leg_label)
        nav_layout.addWidget(self.nav_headline)
        nav_layout.addWidget(self.nav_sub)

        btn_row = QHBoxLayout()
        self.ack_btn = self._btn("Acknowledge", lambda: self.crew_action("acknowledge"))
        self.arrived_btn = self._btn("Arrived on scene", lambda: self.crew_action("arrived_scene"), primary=True)
        self.contact_btn = self._btn("Patient contact", lambda: self.crew_action("patient_contact"))
        self.transport_btn = self._btn("Start transport", lambda: self.crew_action("begin_transport"), primary=True)
        self.complete_btn = self._btn("Complete / Clear", lambda: self.crew_action("arrived_hospital"))
        self.backup_btn = self._btn("Request ALS backup", lambda: self.crew_action("request_backup"))
        self.zoom_in_btn = self._btn("Zoom +", lambda: self._zoom(1))
        self.zoom_out_btn = self._btn("Zoom −", lambda: self._zoom(-1))
        for b in (self.ack_btn, self.arrived_btn, self.contact_btn, self.transport_btn,
                  self.complete_btn, self.backup_btn, self.zoom_in_btn, self.zoom_out_btn):
            btn_row.addWidget(b)
        self.oos_btn = self._btn("Set OOS", lambda: self.crew_action("toggle_oos"))
        btn_row.addWidget(self.oos_btn)
        btn_row.addStretch()
        nav_layout.addLayout(btn_row)

        mdt_row = QHBoxLayout()
        mdt_row.addWidget(label("Destination ED", "Caption"))
        self.hosp_combo = QComboBox()
        mdt_row.addWidget(self.hosp_combo, 1)
        self.set_hosp_btn = self._btn("Set ED", self._set_destination_hospital)
        mdt_row.addWidget(self.set_hosp_btn)
        self.note_input = QLineEdit()
        self.note_input.setPlaceholderText("Radio / CAD note to Operator & receiving ED…")
        self.note_input.setMaxLength(240)
        self.note_send_btn = self._btn("Send note", self._send_radio_note)
        mdt_row.addWidget(self.note_input, 2)
        mdt_row.addWidget(self.note_send_btn)
        nav_layout.addLayout(mdt_row)
        root.addWidget(nav_card)

        map_card, map_layout = card()
        self.map_widget = MiniNavMapWidget(data / "map_tiles")
        map_layout.addWidget(self.map_widget)
        self.call_details = label("No active 112 emergency call assigned to this unit.", "Caption")
        map_layout.addWidget(self.call_details)
        root.addWidget(map_card)
        root.addStretch()

        self.poller = QTimer(self)
        self.poller.timeout.connect(self._check_future)
        self.auto_timer = QTimer(self)
        self.auto_timer.timeout.connect(self.trigger_sync)
        self.auto_timer.start(1500)
        self._load_initial_cache()

    @staticmethod
    def _btn(text: str, cb, *, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        if primary:
            b.setObjectName("Primary")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(cb)
        return b

    def open_web_app(self, portal: str) -> None:
        if not self.relay_url:
            self.portal_hint.setText("Relay URL unavailable in standalone offline mode.")
            return
        tok = self.operator_token if portal == "operator" else self.hosp_tokens.get("demo-fhir", "")
        if tok:
            QApplication.clipboard().setText(tok)
        target = f"{self.relay_url.rstrip('/')}/{portal}"
        QDesktopServices.openUrl(QUrl(target))
        self.portal_hint.setText(f"Opened {target} and copied the {portal} access token to clipboard.")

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
            self.unit_id = str(uid)
            self.last_alerted_call = None
            self._load_initial_cache()
            self.trigger_sync()

    def silence_alert(self) -> None:
        self.siren_muted = True
        self.mute_btn.setText("Alert silenced")
        if (self.current_state or {}).get("active_call"):
            self.crew_action("acknowledge")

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

    @staticmethod
    def _resolve_ambulance_tokens(configuration: tuple[str, str] | None) -> dict[str, str]:
        tokens = local_ambulance_tokens(configuration) if configuration else {}
        env_tok = os.environ.get("SECVERSE_AMBULANCE_TOKEN", "").strip()
        env_uid = os.environ.get("SECVERSE_UNIT_ID", "").strip() or "ALS-101"
        if env_tok and env_uid not in tokens:
            tokens = {**tokens, env_uid: env_tok}
        return tokens

    def _set_destination_hospital(self) -> None:
        hid = self.hosp_combo.currentData()
        if hid:
            self.crew_action("set_hospital", {"hospital_id": str(hid)})

    def _send_radio_note(self) -> None:
        txt = self.note_input.text().strip()
        if txt:
            self.crew_action("add_note", {"text": txt})
            self.note_input.clear()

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

        self.map_widget.set_state(state, online=online)
        unit = (state or {}).get("unit") or {}
        call = (state or {}).get("active_call")
        hosp = (state or {}).get("target_hospital")
        nav = (state or {}).get("navigation") or {}

        status = unit.get("status", "Available")
        leg = nav.get("leg", "Standby")
        self.nav_leg_label.setText(f"{self.unit_id} · {status.upper()} · {leg.upper()}")
        self.nav_headline.setText(nav.get("instruction") or "Awaiting 112 dispatch assignment")
        eta = nav.get("eta_min")
        dist = nav.get("distance_km")
        hosp_name = hosp.get("name") if hosp else "Pending hospital"
        eta_str = f" · ETA {eta} min ({dist} km)" if eta is not None else ""
        if hosp and hosp.get("status") == "Divert":
            self.nav_sub.setText(f"⚠ ED DIVERT ALERT: {hosp_name} is on Divert — select another open hospital below!")
        elif call:
            self.nav_sub.setText(f"Destination ED: {hosp_name}{eta_str}")
        else:
            self.nav_sub.setText("Standby — open Operator Web App (/operator) to assign a 112 call to this unit.")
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
            self.call_details.setText("No active 112 emergency call assigned. Voice encounter charting remains active offline.")

        self.ack_btn.setEnabled(bool(call and not call.get("acknowledged")))
        self.arrived_btn.setEnabled(bool(call and status == "En Route"))
        self.contact_btn.setEnabled(bool(call and not call.get("patient_contact_at")))
        self.transport_btn.setEnabled(bool(call and status in {"On Scene", "En Route"}))
        self.complete_btn.setEnabled(bool(call))
        self.backup_btn.setEnabled(bool(call))

    def shutdown(self) -> None:
        self.auto_timer.stop()
        self.poller.stop()
        self.map_widget.shutdown()
        self.executor.shutdown(wait=False, cancel_futures=True)
