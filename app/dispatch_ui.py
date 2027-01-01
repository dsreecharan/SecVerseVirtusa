from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from app.ambulance_sync import OfflineSyncOutbox
from app.audio.models import play_chime
from app.handover_transfer import local_ambulance_tokens
from app.map_services import TILE_SIZE, TileCache, latlon_to_world_px
from app.ui_components import card, label


class MiniNavMapWidget(QWidget):
    """Offline-first QPainter navigation map using cached slippy tiles plus vector route overlays."""

    def __init__(self, tile_dir: Path):
        super().__init__()
        self.setMinimumHeight(310)
        self.cache = TileCache(tile_dir)
        self.style = "street"
        self.zoom = 14
        self.state: dict | None = None
        self._pix_cache: dict[tuple[str, int, int, int], QPixmap] = {}

    def set_state(self, state: dict | None) -> None:
        self.state = state
        self.update()

    def _tile_pixmap(self, z: int, x: int, y: int) -> QPixmap | None:
        key = (self.style, z, x, y)
        if key in self._pix_cache:
            return self._pix_cache[key]
        raw = self.cache.get_cached(self.style, z, x, y)
        if not raw:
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

        nav = state.get("navigation") or {}
        pts = nav.get("route_points") or unit.get("route_points") or []
        if len(pts) >= 2:
            pen_color = "#7dd3fc" if unit.get("status") == "Transporting" else "#38bdf8"
            painter.setPen(QPen(QColor(pen_color), 3.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            qpts = [to_xy(p[0], p[1]) for p in pts]
            for a, b in zip(qpts, qpts[1:]):
                painter.drawLine(a, b)

        painter.setFont(QFont("Segoe UI", 9, QFont.Weight.DemiBold))
        if hosp and hosp.get("lat") is not None:
            hp = to_xy(hosp["lat"], hosp["lon"])
            painter.setBrush(QColor("#1d4ed8"))
            painter.setPen(QPen(QColor("#ffffff"), 2))
            painter.drawRoundedRect(hp.x() - 10, hp.y() - 10, 20, 20, 4, 4)
            painter.drawText(int(hp.x() - 4), int(hp.y() + 4), "H")
            painter.fillRect(int(hp.x() + 13), int(hp.y() - 9), 185, 18, QColor(7, 19, 38, 220))
            painter.setPen(QColor("#e6f2fa"))
            painter.drawText(int(hp.x() + 17), int(hp.y() + 4), str(hosp.get("name", "Hospital"))[:26])

        if call and call.get("lat") is not None:
            cp = to_xy(call["lat"], call["lon"])
            painter.setBrush(QColor("#ef4444"))
            painter.setPen(QPen(QColor("#ffffff"), 2))
            painter.drawEllipse(cp, 8.5, 8.5)
            lbl = f"{call.get('call_id', 'CALL')} · {str(call.get('priority', '')).split(' ')[0]}"
            painter.fillRect(int(cp.x() + 12), int(cp.y() - 9), 130, 18, QColor(7, 19, 38, 220))
            painter.setPen(QColor("#fecaca"))
            painter.drawText(int(cp.x() + 16), int(cp.y() + 4), lbl)

        if unit and unit.get("lat") is not None:
            up = to_xy(unit["lat"], unit["lon"])
            painter.setBrush(QColor("#38bdf8"))
            painter.setPen(QPen(QColor("#ffffff"), 2.5))
            painter.drawEllipse(up, 9.5, 9.5)
            painter.fillRect(int(up.x() + 12), int(up.y() - 9), 80, 18, QColor(7, 19, 38, 230))
            painter.setPen(QColor("#bae6fd"))
            painter.drawText(int(up.x() + 16), int(up.y() + 4), str(unit.get("unit_id", "EMS")))


class AmbulanceDispatchWidget(QWidget):
    """Offline-first Windows Ambulance POV for 112 assignment alerts, navigation, and live sync."""

    assignment_alert = Signal(dict)
    sync_status_changed = Signal(str, bool)

    def __init__(self, parent, data: Path, configuration: tuple[str, str] | None):
        super().__init__(parent)
        self.data = data
        self.relay_url = configuration[0] if configuration else ""
        self.amb_tokens = local_ambulance_tokens(configuration) if configuration else {}
        self.unit_id = next(iter(self.amb_tokens), "ALS-101")
        self.outbox = OfflineSyncOutbox(data)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="amb-sync")
        self.future = None
        self.siren_muted = False
        self.last_alerted_call: str | None = None
        self.current_state: dict | None = None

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

        self.offline_toggle = QCheckBox("Offline mode (queue locally & sync on reconnect)")
        self.offline_toggle.toggled.connect(lambda _: self.trigger_sync())
        cfg_row.addWidget(self.offline_toggle, 1)

        self.sync_btn = self._btn("Sync now", self.trigger_sync)
        self.mute_btn = self._btn("Silence alert", self.silence_alert)
        cfg_row.addWidget(self.sync_btn)
        cfg_row.addWidget(self.mute_btn)
        top_layout.addLayout(cfg_row)
        root.addWidget(top_card)

        nav_card, nav_layout = card("HeroNotice")
        self.nav_leg_label = label("STANDBY · PATROL", "Badge")
        self.nav_headline = label("Awaiting 112 emergency dispatch assignment", "Title")
        self.nav_sub = label("Offline-first cache ready. Local voice charting stays operational with or without connectivity.", "Caption")
        nav_layout.addWidget(self.nav_leg_label)
        nav_layout.addWidget(self.nav_headline)
        nav_layout.addWidget(self.nav_sub)

        btn_row = QHBoxLayout()
        self.arrived_btn = self._btn("Arrived on scene", lambda: self.crew_action("arrived_scene"), primary=True)
        self.transport_btn = self._btn("Start transport", lambda: self.crew_action("begin_transport"), primary=True)
        self.complete_btn = self._btn("Complete / Clear", lambda: self.crew_action("arrived_hospital"))
        self.zoom_in_btn = self._btn("Zoom +", lambda: self._zoom(1))
        self.zoom_out_btn = self._btn("Zoom −", lambda: self._zoom(-1))
        for b in (self.arrived_btn, self.transport_btn, self.complete_btn, self.zoom_in_btn, self.zoom_out_btn):
            btn_row.addWidget(b)
        btn_row.addStretch()
        nav_layout.addLayout(btn_row)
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
        self.auto_timer.start(3000)
        self._load_initial_cache()

    @staticmethod
    def _btn(text: str, cb, *, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        if primary:
            b.setObjectName("Primary")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(cb)
        return b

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

    def crew_action(self, action: str) -> None:
        self.outbox.queue_dispatch_action(self.unit_id, action)
        _, cached = self.outbox.load_cached_dispatch(self.unit_id)
        pc, pa = self.outbox.pending_counts(self.unit_id)
        if cached:
            self.current_state = cached
        self._render_state(self.current_state, online=not self.offline_toggle.isChecked(), pending_c=pc, pending_a=pa)
        self.trigger_sync()

    def set_configuration(self, configuration: tuple[str, str] | None) -> None:
        self.relay_url = configuration[0] if configuration else ""
        self.amb_tokens = local_ambulance_tokens(configuration) if configuration else {}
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

        self.map_widget.set_state(state)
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
        self.nav_sub.setText(f"Destination ED: {hosp_name}{eta_str}")
        if call:
            self.call_details.setText(
                f"Active Call {call.get('call_id')} ({call.get('priority')}) · "
                f"{call.get('complaint')} · {call.get('location')}"
            )
        else:
            self.call_details.setText("No active 112 emergency call assigned. Voice encounter charting remains active offline.")

        self.arrived_btn.setEnabled(bool(call and status == "En Route"))
        self.transport_btn.setEnabled(bool(call and status in {"On Scene", "En Route"}))
        self.complete_btn.setEnabled(bool(call))

    def shutdown(self) -> None:
        self.auto_timer.stop()
        self.poller.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)
