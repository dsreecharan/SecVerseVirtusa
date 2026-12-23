from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from app.dispatch import DEFAULT_CENTER, DispatchCenter
from app.map_services import (
    MAX_ZOOM,
    MIN_ZOOM,
    TILE_SIZE,
    TILE_STYLES,
    TileCache,
    latlon_to_world_px,
    world_px_to_latlon,
)

OVERLAY_STYLE = """
QPushButton#MapBtn {
    background: rgba(17, 27, 40, 225); color: #F0F7FC;
    border: 1px solid #3B5269; border-radius: 6px; padding: 5px 9px; font-weight: 600;
}
QPushButton#MapBtn:hover { background: rgba(37, 120, 109, 235); border-color: #75E0CD; }
QPushButton#MapLayer {
    background: rgba(17, 27, 40, 220); color: #C8D8E6;
    border: 1px solid #3B5269; border-radius: 6px; padding: 4px 10px; font-size: 12px;
}
QPushButton#MapLayer:checked {
    background: #1A73E8; color: white; border-color: #66A8FF; font-weight: 650;
}
"""


class LiveMapWidget(QWidget):
    """Interactive slippy-tile street/satellite map with Google-Maps-style pan, zoom, and routes."""

    selected = Signal(str, str)
    _tile_loaded = Signal(str, int, int, int, bytes)

    def __init__(self, tile_dir: Path, live_network: bool = True):
        super().__init__()
        self.cache = TileCache(tile_dir)
        self.live_network = live_network
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="map-tiles")
        self.in_flight: set[tuple[str, int, int, int]] = set()
        self.memory_tiles: dict[tuple[str, int, int, int], QPixmap] = {}
        self.style_key = "street"
        self.zoom = 13
        self.view_lat, self.view_lon = DEFAULT_CENTER
        self.center: DispatchCenter | None = None
        self.selected_call_id: str | None = None
        self.selected_unit_id: str | None = None
        self.selected_hospital_id: str | None = None
        self._drag_origin: QPointF | None = None
        self._drag_moved = False

        self.setMinimumHeight(210)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setStyleSheet(OVERLAY_STYLE)
        self.setAccessibleName("Google Maps style live emergency dispatch map")
        self._tile_loaded.connect(self._store_tile)
        self._build_overlay_controls()

    def _build_overlay_controls(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.addStretch(1)
        bottom = QHBoxLayout()

        self.layer_buttons: dict[str, QPushButton] = {}
        for key, (label_text, _) in TILE_STYLES.items():
            btn = QPushButton(label_text)
            btn.setObjectName("MapLayer")
            btn.setCheckable(True)
            btn.setChecked(key == self.style_key)
            btn.clicked.connect(lambda _checked, k=key: self.set_style(k))
            self.layer_buttons[key] = btn
            bottom.addWidget(btn)

        bottom.addStretch(1)
        for text, slot in (("+", lambda: self.step_zoom(1)), ("−", lambda: self.step_zoom(-1)), ("⌖", self.recenter)):
            btn = QPushButton(text)
            btn.setObjectName("MapBtn")
            btn.setFixedWidth(32)
            btn.clicked.connect(slot)
            bottom.addWidget(btn)
        outer.addLayout(bottom)

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)

    def set_style(self, style_key: str) -> None:
        if style_key not in TILE_STYLES:
            return
        self.style_key = style_key
        for key, btn in self.layer_buttons.items():
            btn.setChecked(key == style_key)
        self.update()

    def set_view(self, lat: float, lon: float, zoom: int | None = None) -> None:
        self.view_lat, self.view_lon = lat, lon
        if zoom is not None:
            self.zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
        self.update()

    def step_zoom(self, delta: int) -> None:
        self.zoom = max(MIN_ZOOM, min(MAX_ZOOM, self.zoom + delta))
        self.update()

    def recenter(self) -> None:
        if self.center:
            if call := self.center.find_call(self.selected_call_id):
                self.set_view(call.lat, call.lon, 13)
                return
            self.set_view(self.center.center_lat, self.center.center_lon, 13)

    def set_state(self, center: DispatchCenter, call_id: str | None, unit_id: str | None,
                  hospital_id: str | None) -> None:
        self.center = center
        self.selected_call_id = call_id
        self.selected_unit_id = unit_id
        self.selected_hospital_id = hospital_id
        self.update()

    def _latlon_to_screen(self, lat: float, lon: float) -> QPointF:
        cx, cy = latlon_to_world_px(self.view_lat, self.view_lon, self.zoom)
        px, py = latlon_to_world_px(lat, lon, self.zoom)
        return QPointF(self.width() / 2.0 + (px - cx), self.height() / 2.0 + (py - cy))

    def _screen_to_latlon(self, sx: float, sy: float) -> tuple[float, float]:
        cx, cy = latlon_to_world_px(self.view_lat, self.view_lon, self.zoom)
        return world_px_to_latlon(cx + (sx - self.width() / 2.0), cy + (sy - self.height() / 2.0), self.zoom)

    def _request_tile(self, style: str, z: int, x: int, y: int) -> QPixmap | None:
        key = (style, z, x, y)
        if pix := self.memory_tiles.get(key):
            return pix
        try:
            raw = self.cache.get_cached(style, z, x, y)
        except ValueError:
            return None
        if raw:
            pix = self._decode_pixmap(raw)
            if pix:
                self._cache_memory(key, pix)
                return pix
        if not self.live_network or key in self.in_flight:
            return None
        self.in_flight.add(key)

        def load() -> None:
            data = self.cache.fetch_tile(style, z, x, y)
            self._tile_loaded.emit(style, z, x, y, data or b"")

        try:
            self.executor.submit(load)
        except RuntimeError:
            self.in_flight.discard(key)
        return None

    def _store_tile(self, style: str, z: int, x: int, y: int, data: bytes) -> None:
        key = (style, z, x, y)
        self.in_flight.discard(key)
        if data and (pix := self._decode_pixmap(data)):
            self._cache_memory(key, pix)
            self.update()

    def _cache_memory(self, key: tuple[str, int, int, int], pix: QPixmap) -> None:
        if len(self.memory_tiles) > 220:
            self.memory_tiles.clear()
        self.memory_tiles[key] = pix

    @staticmethod
    def _decode_pixmap(data: bytes) -> QPixmap | None:
        img = QImage.fromData(data)
        return QPixmap.fromImage(img) if not img.isNull() else None

    def wheelEvent(self, event) -> None:
        delta = 1 if event.angleDelta().y() > 0 else -1
        new_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self.zoom + delta))
        if new_zoom == self.zoom:
            return
        pos = event.position()
        anchor_lat, anchor_lon = self._screen_to_latlon(pos.x(), pos.y())
        self.zoom = new_zoom
        ax, ay = latlon_to_world_px(anchor_lat, anchor_lon, self.zoom)
        new_cx = ax - (pos.x() - self.width() / 2.0)
        new_cy = ay - (pos.y() - self.height() / 2.0)
        self.view_lat, self.view_lon = world_px_to_latlon(new_cx, new_cy, self.zoom)
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.position()
            self._drag_moved = False

    def mouseMoveEvent(self, event) -> None:
        if self._drag_origin is None:
            return
        delta = event.position() - self._drag_origin
        if math.hypot(delta.x(), delta.y()) > 3.0:
            self._drag_moved = True
        cx, cy = latlon_to_world_px(self.view_lat, self.view_lon, self.zoom)
        self.view_lat, self.view_lon = world_px_to_latlon(cx - delta.x(), cy - delta.y(), self.zoom)
        self._drag_origin = event.position()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        was_drag = self._drag_moved
        self._drag_origin = None
        if not was_drag and self.center:
            self._select_nearest_marker(event.position())

    def _select_nearest_marker(self, pos: QPointF) -> None:
        candidates: list[tuple[float, str, str]] = []
        for call in self.center.calls:
            if call.status != "Cleared":
                pt = self._latlon_to_screen(call.lat, call.lon)
                candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "call", call.call_id))
        for unit in self.center.ambulances:
            pt = self._latlon_to_screen(unit.lat, unit.lon)
            candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "unit", unit.unit_id))
        for hospital in self.center.hospitals:
            pt = self._latlon_to_screen(hospital.lat, hospital.lon)
            candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "hospital", hospital.hospital_id))
        if candidates:
            dist, kind, identifier = min(candidates, key=lambda item: item[0])
            if dist <= 28.0:
                self.selected.emit(kind, identifier)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        bg = QColor("#E5E9EC" if self.style_key in {"street", "osm", "bhuvan"} else "#0D1826")
        painter.fillRect(self.rect(), bg)

        self._draw_tiles(painter)
        if self.center:
            self._draw_routes(painter)
            self._draw_hospitals(painter)
            self._draw_calls(painter)
            self._draw_ambulances(painter)
        self._draw_hud(painter)

    def _draw_tiles(self, painter: QPainter) -> None:
        cx, cy = latlon_to_world_px(self.view_lat, self.view_lon, self.zoom)
        left_px = cx - self.width() / 2.0
        top_px = cy - self.height() / 2.0
        tiles_count = 2 ** self.zoom
        tx0 = int(math.floor(left_px / TILE_SIZE))
        ty0 = int(math.floor(top_px / TILE_SIZE))
        tx1 = int(math.floor((left_px + self.width()) / TILE_SIZE))
        ty1 = int(math.floor((top_px + self.height()) / TILE_SIZE))

        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                if not (0 <= ty < tiles_count):
                    continue
                wx = tx % tiles_count
                sx = tx * TILE_SIZE - left_px
                sy = ty * TILE_SIZE - top_px
                pix = self._request_tile(self.style_key, self.zoom, wx, ty)
                if pix:
                    painter.drawPixmap(int(sx), int(sy), TILE_SIZE, TILE_SIZE, pix)
                else:
                    grid_col = QColor("#CBD5E1" if self.style_key in {"street", "osm", "bhuvan"} else "#1A2B3F")
                    painter.setPen(grid_col)
                    painter.drawRect(int(sx), int(sy), TILE_SIZE, TILE_SIZE)

    def _draw_polyline(self, painter: QPainter, points: list[tuple[float, float]], color: QColor, width: float) -> None:
        if len(points) < 2:
            return
        path = QPainterPath()
        first = self._latlon_to_screen(*points[0])
        path.moveTo(first)
        for lat, lon in points[1:]:
            path.lineTo(self._latlon_to_screen(lat, lon))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(15, 25, 38, 190), width + 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(path)
        painter.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPath(path)

    def _draw_routes(self, painter: QPainter) -> None:
        for call in self.center.calls:
            if call.status == "Cleared":
                continue
            unit = self.center.find_unit(call.assigned_unit_id)
            hospital = self.center.find_hospital(call.hospital_id)
            if unit:
                pts = [(unit.lat, unit.lon), *unit.route_points] if unit.route_points else [
                    (unit.lat, unit.lon), (call.lat, call.lon)
                ]
                if unit.status == "En Route":
                    self._draw_polyline(painter, pts, QColor("#1A73E8"), 4.2)
                elif unit.status == "Transporting" and hospital:
                    tpts = [(unit.lat, unit.lon), *unit.route_points] if unit.route_points else [
                        (unit.lat, unit.lon), (hospital.lat, hospital.lon)
                    ]
                    self._draw_polyline(painter, tpts, QColor("#00BFA5"), 4.2)
            if hospital and (not unit or unit.status != "Transporting"):
                hpts = unit.hospital_route_points if (unit and unit.hospital_route_points) else [
                    (call.lat, call.lon), (hospital.lat, hospital.lon)
                ]
                painter.setPen(QPen(QColor("#1A73E8"), 2.2, Qt.PenStyle.DashLine))
                path = QPainterPath()
                path.moveTo(self._latlon_to_screen(*hpts[0]))
                for lat, lon in hpts[1:]:
                    path.lineTo(self._latlon_to_screen(lat, lon))
                painter.drawPath(path)

    def _draw_pill_label(self, painter: QPainter, x: float, y: float, text: str, accent: QColor) -> None:
        font = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        painter.setFont(font)
        w = painter.fontMetrics().horizontalAdvance(text) + 12
        h = 18
        rect = QRectF(x, y, w, h)
        painter.setPen(QPen(accent, 1))
        painter.setBrush(QColor(15, 24, 36, 225))
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(QColor("#F2F7FC"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _draw_hospitals(self, painter: QPainter) -> None:
        for hospital in self.center.hospitals:
            pt = self._latlon_to_screen(hospital.lat, hospital.lon)
            bg = QColor("#1A73E8" if hospital.status == "Open" else "#EA8600" if hospital.status == "Busy" else "#D93025")
            if hospital.hospital_id == self.selected_hospital_id:
                painter.setPen(QPen(QColor("#FFFFFF"), 2.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(QRectF(pt.x() - 12, pt.y() - 12, 24, 24), 6, 6)
            painter.setPen(QPen(QColor("#FFFFFF"), 1.5))
            painter.setBrush(bg)
            painter.drawRoundedRect(QRectF(pt.x() - 9, pt.y() - 9, 18, 18), 4, 4)
            painter.setPen(QColor("#FFFFFF"))
            painter.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            painter.drawText(QRectF(pt.x() - 9, pt.y() - 9, 18, 18), Qt.AlignmentFlag.AlignCenter, "H")
            short_name = " ".join(hospital.name.split()[:2])[:18]
            self._draw_pill_label(painter, pt.x() + 12, pt.y() - 9, f"{short_name} · {hospital.ed_beds_free} ED", bg)

    def _draw_calls(self, painter: QPainter) -> None:
        for call in self.center.calls:
            if call.status == "Cleared":
                continue
            pt = self._latlon_to_screen(call.lat, call.lon)
            color = QColor("#EA4335" if call.priority == "P1 Critical" else "#FB8C00" if call.priority == "P2 Urgent" else "#546E7A")
            if call.call_id == self.selected_call_id:
                painter.setPen(QPen(color, 2, Qt.PenStyle.DashLine))
                painter.setBrush(QColor(color.red(), color.green(), color.blue(), 45))
                painter.drawEllipse(pt, 18, 18)
            pin = QPainterPath()
            pin.moveTo(pt.x(), pt.y())
            pin.cubicTo(pt.x() - 11, pt.y() - 12, pt.x() - 11, pt.y() - 25, pt.x(), pt.y() - 25)
            pin.cubicTo(pt.x() + 11, pt.y() - 25, pt.x() + 11, pt.y() - 12, pt.x(), pt.y())
            painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
            painter.setBrush(color)
            painter.drawPath(pin)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawEllipse(QPointF(pt.x(), pt.y() - 16), 3.2, 3.2)
            self._draw_pill_label(painter, pt.x() + 11, pt.y() - 24, f"{call.call_id} · {call.priority.split()[0]}", color)

    def _draw_ambulances(self, painter: QPainter) -> None:
        for unit in self.center.ambulances:
            pt = self._latlon_to_screen(unit.lat, unit.lon)
            color = QColor("#00BFA5" if unit.status == "Available" else "#FB8C00" if unit.status == "On Scene" else "#1A73E8")
            if unit.unit_id == self.selected_unit_id:
                painter.setPen(QPen(QColor("#FFFFFF"), 2.2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pt, 14, 14)
            painter.setPen(QPen(QColor("#FFFFFF"), 1.8))
            painter.setBrush(color)
            painter.drawEllipse(pt, 10, 10)
            angle = math.radians(unit.heading_deg - 90.0)
            tip = QPointF(pt.x() + math.cos(angle) * 7, pt.y() + math.sin(angle) * 7)
            left = QPointF(pt.x() + math.cos(angle + 2.3) * 5, pt.y() + math.sin(angle + 2.3) * 5)
            right = QPointF(pt.x() + math.cos(angle - 2.3) * 5, pt.y() + math.sin(angle - 2.3) * 5)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawPolygon(QPolygonF([tip, left, right]))
            self._draw_pill_label(painter, pt.x() + 12, pt.y() + 2, f"{unit.unit_id} · {round(unit.speed_kmh)} km/h", color)

    def _draw_hud(self, painter: QPainter) -> None:
        text = f"Zoom {self.zoom}  •  © Esri · OpenStreetMap · ISRO Bhuvan  •  SIMULATED CAD"
        painter.setFont(QFont("Segoe UI", 8))
        w = painter.fontMetrics().horizontalAdvance(text) + 16
        rect = QRectF(self.width() - w - 10, 10, w, 22)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(15, 24, 36, 200))
        painter.drawRoundedRect(rect, 4, 4)
        painter.setPen(QColor("#D0DCE8"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
