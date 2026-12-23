from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QImage, QPageSize, QPainter, QPen, QPolygonF, QPixmap
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.dispatch import DispatchCenter, SECTOR_BOUNDS, haversine_km
from app.encounters import PENDING, describe
from app.reporting import clinical_clock, timeline_order
from app.settings import Settings
from app.worker import Worker

PAGES = ("Overview", "Encounter timeline", "Voice intelligence", "Simulated monitor",
         "Operator dispatch", "Patient records", "Reports & export", "System diagnostics", "Settings")
STYLE = """
QWidget { background: #111B28; color: #DFEAF3; font-family: 'Segoe UI'; font-size: 14px; }
QLabel#Brand { color: #F0F7FC; font-size: 25px; font-weight: 650; }
QLabel#Subtitle, QLabel#Caption { color: #9BADC0; }
QLabel#Heading { font-size: 26px; font-weight: 650; color: #F2F7FC; }
QLabel#Section { font-size: 16px; font-weight: 650; color: #F2F7FC; }
QLabel#Metric { font-size: 23px; font-weight: 650; color: #F2F7FC; }
QLabel#Accent { color: #75E0CD; font-weight: 650; }
QLabel#Status { color: #75E0CD; padding: 8px 12px; background: #192B31; border-radius: 6px; }
QLabel#Warning { color: #FFC484; }
QFrame#Sidebar { background: #0B1420; border-right: 1px solid #26374B; }
QFrame#Sidebar QLabel { background: transparent; }
QFrame#Card { background: #172434; border: 1px solid #2B3D52; border-radius: 9px; }
QFrame#Card QLabel { background: transparent; }
QListWidget#Navigation { background: transparent; border: 0; outline: 0; }
QListWidget::item { padding: 9px 12px; border-radius: 6px; }
QListWidget::item:selected { background: #1D3944; color: #A2F0DF; }
QListWidget#Navigation::item { margin: 2px 0; }
QTableWidget, QListWidget, QPlainTextEdit, QScrollArea {
    background: #132030; border: 1px solid #2B3D52; border-radius: 6px; }
QTableWidget { gridline-color: #283C50; alternate-background-color: #19293B; }
QTableWidget::item { padding: 5px; }
QHeaderView::section { background: #1D2D40; color: #B6C8DA; padding: 9px; border: 0; }
QLineEdit, QComboBox { background: #142232; border: 1px solid #3B5269; border-radius: 6px; padding: 8px; }
QPushButton { background: #203348; border: 1px solid #405970; border-radius: 6px; padding: 8px 13px; }
QPushButton#Primary { background: #25786D; border-color: #328C80; color: white; font-weight: 650; }
QPushButton:hover, QPushButton#Primary:hover { background: #2A544F; }
QPushButton:disabled { color: #7C8DA0; background: #172433; border-color: #293A4D; }
QProgressBar { background: #25364C; border: 0; border-radius: 5px; min-height: 10px; max-height: 10px; }
QProgressBar::chunk { background: #59D5BE; border-radius: 5px; }
"""


def label(text: str, role: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(role)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


def panel(title: str, text: str) -> tuple[QFrame, QLabel]:
    card = QFrame()
    card.setObjectName("Card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(17, 15, 17, 15)
    layout.addWidget(label(title, "Caption"))
    value = label(text, "Metric")
    layout.addWidget(value)
    return card, value


def table(headers: tuple[str, ...], stretch: int = -1) -> QTableWidget:
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setAlternatingRowColors(True)
    widget.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(36)
    header = widget.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(stretch % len(headers), QHeaderView.ResizeMode.Stretch)
    return widget


def fill_table(widget: QTableWidget, rows: list[tuple]) -> None:
    scroll = widget.verticalScrollBar()
    position = scroll.value()
    widget.setUpdatesEnabled(False)
    widget.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            if value in {"Confirmed", "SIMULATED", "Reviewed", "Available", "Open"}:
                item.setForeground(QColor("#7FE5CE"))
            elif value in {"Pending", "Deferred", "Unconfirmed", "Busy", "On Scene", "P2 Urgent", "Dispatched"}:
                item.setForeground(QColor("#FFC484"))
            elif value in {"P1 Critical", "Divert", "Queued"}:
                item.setForeground(QColor("#FF8585"))
            elif value in {"En Route", "Transporting"}:
                item.setForeground(QColor("#7AB8FF"))
            widget.setItem(i, j, item)
    widget.setUpdatesEnabled(True)
    scroll.setValue(position)


def local_clock(value: str | None) -> str:
    if value and "T" in value:
        return datetime.fromisoformat(value).astimezone().strftime("%d %b %H:%M:%S")
    return value or "Unknown"


def pdf_image(path: Path, scale: float = 1.35, index: int = 0) -> QImage:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        page = document[index]
        try:
            bitmap = page.render(scale=scale)
            try:
                image = bitmap.to_pil().convert("RGB")
                width, height = image.size
                return QImage(image.tobytes(), width, height, width * 3, QImage.Format.Format_RGB888).copy()
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        document.close()


def paint_print_job(path: Path, printer: QPrinter) -> bool:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(path)
    try:
        pages = len(document)
    finally:
        document.close()
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    painter = QPainter()
    if not painter.begin(printer):
        return False
    submitted = False
    try:
        for index in range(pages):
            if index and not printer.newPage():
                break
            image = pdf_image(path, 2.5, index)
            painter.save()
            viewport = painter.viewport()
            size = image.size().scaled(viewport.size(), Qt.AspectRatioMode.KeepAspectRatio)
            painter.setViewport(viewport.x(), viewport.y(), size.width(), size.height())
            painter.setWindow(image.rect())
            painter.drawImage(0, 0, image)
            painter.restore()
        else:
            submitted = pages > 0
    finally:
        ended = painter.end()
    return submitted and ended and printer.printerState() not in {QPrinter.PrinterState.Error, QPrinter.PrinterState.Aborted}


class MonitorTrace(QWidget):
    def __init__(self):
        super().__init__()
        self.samples = []
        self.setMinimumHeight(145)
        self.setAccessibleName("Synthetic measurement history chart")

    def set_samples(self, samples: list) -> None:
        self.samples = samples[-24:]
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#132030"))
        values = [float(item["fields"]["value"]) for item in self.samples if item["fields"]["value"] is not None]
        if not values:
            painter.setPen(QColor("#9BADC0"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Waiting for synthetic samples")
            return
        minimum, maximum = min(values) - 1, max(values) + 1
        graph = self.rect().adjusted(54, 12, -17, -29)
        for index in range(3):
            fraction = index / 2
            y = graph.top() + graph.height() * fraction
            painter.setPen(QColor("#344961"))
            painter.drawLine(QPointF(graph.left(), y), QPointF(graph.right(), y))
            painter.setPen(QColor("#A1B3C6"))
            painter.drawText(QPointF(10, y + 4), f"{maximum - fraction * (maximum - minimum):.1f}")
        painter.setPen(QColor("#A1B3C6"))
        painter.drawText(QPointF(graph.left(), graph.bottom() + 23), local_clock(self.samples[0]["clinical_time"]))
        last_time = local_clock(self.samples[-1]["clinical_time"])
        if len(self.samples) > 1:
            painter.drawText(QPointF(graph.right() - painter.fontMetrics().horizontalAdvance(last_time),
                                     graph.bottom() + 23), last_time)
        painter.setPen(QPen(QColor("#75E0CD"), 2))
        prior = None
        for index, item in enumerate(self.samples):
            value = item["fields"]["value"]
            if value is None:
                prior = None
                continue
            x = graph.left() + graph.width() * index / max(1, len(self.samples) - 1)
            y = graph.top() + (maximum - float(value)) / (maximum - minimum) * graph.height()
            point = QPointF(x, y)
            painter.drawEllipse(point, 3, 3)
            if prior is not None:
                painter.drawLine(prior, point)
            prior = point


class DispatchMap(QWidget):
    """Interactive 2D tactical CAD map showing ambulances, 911 calls, and nearby hospitals."""

    selected = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.center: DispatchCenter | None = None
        self.selected_call_id: str | None = None
        self.selected_unit_id: str | None = None
        self.selected_hospital_id: str | None = None
        self.setMinimumHeight(255)
        self.setAccessibleName("Live 911 operator tactical dispatch map")

    def set_state(self, center: DispatchCenter, call_id: str | None, unit_id: str | None,
                  hospital_id: str | None) -> None:
        self.center = center
        self.selected_call_id = call_id
        self.selected_unit_id = unit_id
        self.selected_hospital_id = hospital_id
        self.update()

    def _project(self, lat: float, lon: float) -> QPointF:
        area = self.rect().adjusted(26, 26, -26, -26)
        min_lat, max_lat, min_lon, max_lon = SECTOR_BOUNDS
        x = area.left() + ((lon - min_lon) / (max_lon - min_lon)) * area.width()
        y = area.bottom() - ((lat - min_lat) / (max_lat - min_lat)) * area.height()
        return QPointF(x, y)

    def mousePressEvent(self, event) -> None:
        if not self.center:
            return
        pos = event.position()
        candidates: list[tuple[float, str, str]] = []
        for call in self.center.calls:
            if call.status != "Cleared":
                pt = self._project(call.lat, call.lon)
                candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "call", call.call_id))
        for unit in self.center.ambulances:
            pt = self._project(unit.lat, unit.lon)
            candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "unit", unit.unit_id))
        for hospital in self.center.hospitals:
            pt = self._project(hospital.lat, hospital.lon)
            candidates.append((math.hypot(pt.x() - pos.x(), pt.y() - pos.y()), "hospital", hospital.hospital_id))
        if candidates:
            dist, kind, identifier = min(candidates, key=lambda item: item[0])
            if dist <= 26.0:
                self.selected.emit(kind, identifier)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#0D1826"))
        area = self.rect().adjusted(26, 26, -26, -26)
        painter.setPen(QColor("#1A2B3F"))
        for step in range(7):
            x = area.left() + area.width() * step / 6
            y = area.top() + area.height() * step / 6
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        painter.setPen(QColor("#2B3D52"))
        painter.drawRect(area)
        if not self.center:
            return
        if selected_call := self.center.find_call(self.selected_call_id):
            center_pt = self._project(selected_call.lat, selected_call.lon)
            painter.setPen(QPen(QColor(117, 224, 205, 45), 1, Qt.PenStyle.DashLine))
            painter.drawEllipse(center_pt, 58, 58)
            painter.drawEllipse(center_pt, 115, 115)
        for call in self.center.calls:
            if call.status == "Cleared":
                continue
            call_pt = self._project(call.lat, call.lon)
            if unit := self.center.find_unit(call.assigned_unit_id):
                unit_pt = self._project(unit.lat, unit.lon)
                painter.setPen(QPen(QColor("#75E0CD"), 1.7, Qt.PenStyle.DashLine))
                painter.drawLine(unit_pt, call_pt)
            if hospital := self.center.find_hospital(call.hospital_id):
                hosp_pt = self._project(hospital.lat, hospital.lon)
                painter.setPen(QPen(QColor("#7AB8FF"), 1.5, Qt.PenStyle.DotLine))
                painter.drawLine(call_pt, hosp_pt)
        for hospital in self.center.hospitals:
            pt = self._project(hospital.lat, hospital.lon)
            color = QColor("#7AB8FF" if hospital.status == "Open" else "#FFC484" if hospital.status == "Busy" else "#FF8585")
            if hospital.hospital_id == self.selected_hospital_id:
                painter.setPen(QPen(QColor("#FFFFFF"), 2))
                painter.drawRect(int(pt.x() - 10), int(pt.y() - 10), 20, 20)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(int(pt.x() - 7), int(pt.y() - 7), 14, 14, 3, 3)
            painter.setPen(QColor("#0B1420"))
            painter.drawText(int(pt.x() - 4), int(pt.y() + 4), "H")
            painter.setPen(QColor("#C6D7E6"))
            painter.drawText(QPointF(pt.x() + 11, pt.y() + 4), f"{hospital.name.split()[0]} ({hospital.ed_beds_free})")
        for call in self.center.calls:
            if call.status == "Cleared":
                continue
            pt = self._project(call.lat, call.lon)
            color = QColor("#FF6B6B" if call.priority == "P1 Critical" else "#FFC484" if call.priority == "P2 Urgent" else "#B6C8DA")
            if call.call_id == self.selected_call_id:
                painter.setPen(QPen(QColor("#FFFFFF"), 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pt, 13, 13)
            diamond = QPolygonF([
                QPointF(pt.x(), pt.y() - 8), QPointF(pt.x() + 8, pt.y()),
                QPointF(pt.x(), pt.y() + 8), QPointF(pt.x() - 8, pt.y()),
            ])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawPolygon(diamond)
            painter.setPen(QColor("#F2F7FC"))
            painter.drawText(QPointF(pt.x() + 11, pt.y() - 3), call.call_id)
        for unit in self.center.ambulances:
            pt = self._project(unit.lat, unit.lon)
            color = QColor("#7FE5CE" if unit.status == "Available" else "#FFC484" if unit.status == "On Scene" else "#7AB8FF")
            if unit.unit_id == self.selected_unit_id:
                painter.setPen(QPen(QColor("#FFFFFF"), 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(pt, 12, 12)
            angle = math.radians(unit.heading_deg - 90.0)
            tip = QPointF(pt.x() + math.cos(angle) * 9, pt.y() + math.sin(angle) * 9)
            left = QPointF(pt.x() + math.cos(angle + 2.4) * 7, pt.y() + math.sin(angle + 2.4) * 7)
            right = QPointF(pt.x() + math.cos(angle - 2.4) * 7, pt.y() + math.sin(angle - 2.4) * 7)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([tip, left, right]))
            painter.setPen(color)
            painter.drawText(QPointF(pt.x() + 10, pt.y() + 11), unit.unit_id)
        painter.setPen(QColor("#9BADC0"))
        painter.drawText(QPointF(area.left() + 6, area.top() + 14),
                         "SIMULATED CAD SECTOR  •  ◆ 911 Call   ▲ Ambulance   ■ Hospital (ED beds)")


class Window(QMainWindow):
    def __init__(self, settings: Settings, listen: bool = True, demonstration: bool = False,
                 start_worker: bool = True):
        super().__init__()
        self.settings = settings
        self.current = None
        self.record_list = []
        self.latest_path = None
        self.dispatch = DispatchCenter.demo()
        self.selected_call_id = self.dispatch.calls[1].call_id
        self.selected_unit_id = self.dispatch.ambulances[0].unit_id
        self.selected_hospital_id = self.dispatch.hospitals[0].hospital_id
        self.worker = Worker(settings, listen, demonstration)
        self.setWindowTitle("SecVerse Edge — Clinical Command Center")
        self.resize(1200, 770)
        self.setMinimumSize(940, 650)
        self.setStyleSheet(STYLE)
        self.build(listen, demonstration)
        self.connect_worker()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        if start_worker:
            self.worker.start()

    def build(self, listen: bool, demonstration: bool) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(214)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(16, 24, 16, 18)
        side.addWidget(label("SecVerse Edge", "Brand"))
        side.addWidget(label("CLINICAL COMMAND CENTER", "Subtitle"))
        side.addSpacing(23)
        nav = QListWidget()
        nav.setObjectName("Navigation")
        nav.addItems(PAGES)
        side.addWidget(nav, 1)
        side.addWidget(label("SYNTHETIC TRAINING ENVIRONMENT", "Accent"))
        side.addWidget(label(f'Wake phrase  “{self.settings.wake_phrase}”', "Caption"))
        root.addWidget(sidebar)

        workspace = QVBoxLayout()
        workspace.setContentsMargins(26, 19, 26, 17)
        workspace.setSpacing(12)
        top = QHBoxLayout()
        self.heading = label(PAGES[0], "Heading")
        self.pipeline_state = label("Initializing", "Status")
        top.addWidget(self.heading)
        top.addStretch()
        top.addWidget(self.pipeline_state)
        workspace.addLayout(top)
        self.stack = QStackedWidget()
        workspace.addWidget(self.stack, 1)
        self.warning = label("", "Warning")
        self.warning.hide()
        workspace.addWidget(self.warning)
        root.addLayout(workspace, 1)
        self.build_overview()
        self.build_timeline()
        self.build_voice(demonstration)
        self.build_monitor()
        self.build_dispatch()
        self.build_records()
        self.build_reports()
        self.build_diagnostics()
        self.build_settings(listen)
        self.refresh_dispatch()
        nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        nav.currentTextChanged.connect(self.heading.setText)
        nav.setCurrentRow(0)

    def page(self) -> QVBoxLayout:
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(11)
        self.stack.addWidget(body)
        return layout

    def button(self, text: str, callback, primary: bool = False) -> QPushButton:
        button = QPushButton(text)
        if primary:
            button.setObjectName("Primary")
        button.clicked.connect(callback)
        return button

    def build_overview(self) -> None:
        layout = self.page()
        self.guidance = label(f'Say “{self.settings.wake_phrase}, start a new encounter” to begin.', "Accent")
        layout.addWidget(self.guidance)
        row = QHBoxLayout()
        for name, title, value in (("encounter", "Active encounter", "No open encounter"),
                                   ("pending", "Awaiting verification", "0"),
                                   ("monitor", "Simulated monitor", "Disconnected")):
            card, metric = panel(title, value)
            setattr(self, name + "_metric", metric)
            row.addWidget(card, 1)
        layout.addLayout(row)
        self.ready_label = label("Initialising local models", "Caption")
        layout.addWidget(self.ready_label)
        layout.addWidget(label("Recent documentation", "Section"))
        self.recent = table(("Clinical time", "Type", "Documentation", "Verification"), 2)
        layout.addWidget(self.recent, 1)

    def build_timeline(self) -> None:
        layout = self.page()
        self.timeline_status = label("Waiting for an encounter", "Caption")
        layout.addWidget(self.timeline_status)
        self.timeline = table(("Clinical time", "Type", "Documentation", "Verification"), 2)
        layout.addWidget(self.timeline, 1)
        self.evidence_toggle = QPushButton("Show selected entry evidence")
        self.evidence_toggle.setCheckable(True)
        self.evidence_panel = QPlainTextEdit()
        self.evidence_panel.setReadOnly(True)
        self.evidence_panel.setMaximumHeight(210)
        self.evidence_panel.setPlaceholderText("Select a clinical entry to examine its evidence.")
        self.evidence_panel.hide()
        self.evidence_toggle.toggled.connect(self.evidence_panel.setVisible)
        self.timeline.itemSelectionChanged.connect(self.inspect_event)
        layout.addWidget(self.evidence_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.evidence_panel)

    def build_voice(self, demonstration: bool) -> None:
        layout = self.page()
        toolbar = QHBoxLayout()
        self.arm_button = self.button("Listen now", lambda: self.worker.submit("listen"), True)
        self.arm_button.setEnabled(False)
        toolbar.addWidget(self.arm_button)
        toolbar.addWidget(label("Microphone input level", "Caption"))
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        toolbar.addWidget(self.meter, 1)
        layout.addLayout(toolbar)
        if demonstration:
            self.demo = QLineEdit()
            self.demo.setPlaceholderText("Synthetic sample to synthesize and transcribe")
            self.demo.returnPressed.connect(lambda: self.worker.submit("sample", self.demo.text()))
            layout.addWidget(self.demo)
        layout.addWidget(label("Live transcription", "Section"))
        self.voice_log = QPlainTextEdit()
        self.voice_log.setReadOnly(True)
        self.voice_log.setMaximumBlockCount(100)
        layout.addWidget(self.voice_log, 2)
        layout.addWidget(label("Extracted entities from latest dictation", "Section"))
        self.voice_entities = table(("Model task", "Label", "Source text"), 2)
        layout.addWidget(self.voice_entities, 1)
        layout.addWidget(label("Latest assistant response", "Section"))
        self.assistant_reply = label("Waiting for audio", "Caption")
        layout.addWidget(self.assistant_reply)

    def build_monitor(self) -> None:
        layout = self.page()
        row = QHBoxLayout()
        self.monitor_status = label("Synthetic device disconnected", "Accent")
        row.addWidget(self.monitor_status, 1)
        self.connect_button = self.button("Connect simulator", self.toggle_simulator, True)
        self.connect_button.setEnabled(False)
        row.addWidget(self.connect_button)
        layout.addLayout(row)
        self.device_table = table(("Measurement", "Value", "Measured", "Signal", "Source"), 4)
        layout.addWidget(self.device_table)
        header = QHBoxLayout()
        header.addWidget(label("Measurement history", "Section"), 1)
        self.graph_metric = QComboBox()
        self.graph_metric.addItems(["Heart rate", "SpO2", "Respiratory rate", "Temperature", "Blood glucose"])
        self.graph_metric.currentTextChanged.connect(self.update_trace)
        header.addWidget(self.graph_metric)
        layout.addLayout(header)
        self.trace = MonitorTrace()
        layout.addWidget(self.trace)
        self.device_history = table(("Measured", "Measurement", "Value", "Source"), 3)
        layout.addWidget(self.device_history)

    def build_dispatch(self) -> None:
        layout = self.page()
        kpis = QHBoxLayout()
        for name, title, value in (
            ("cad_calls", "Live 911 calls", "0"),
            ("cad_available", "Units available", "0"),
            ("cad_active", "Units active", "0"),
            ("cad_hospitals", "Open hospitals", "0"),
        ):
            card, metric = panel(title, value)
            setattr(self, name + "_metric", metric)
            kpis.addWidget(card, 1)
        layout.addLayout(kpis)

        toolbar = QHBoxLayout()
        self.cad_toggle = self.button("Pause CAD feed", self.toggle_cad_feed)
        self.cad_new_call = self.button("Simulate 911 call", self.simulate_911_call)
        self.cad_dispatch_btn = self.button("Dispatch nearest unit", self.dispatch_selected_call, True)
        self.cad_route_btn = self.button("Route to hospital", self.route_to_selected_hospital)
        self.cad_clear_btn = self.button("Clear call", self.clear_selected_call)
        for btn in (self.cad_toggle, self.cad_new_call, self.cad_dispatch_btn, self.cad_route_btn, self.cad_clear_btn):
            toolbar.addWidget(btn)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        top_split = QHBoxLayout()
        map_col = QVBoxLayout()
        self.dispatch_map = DispatchMap()
        self.dispatch_map.selected.connect(self.select_map_entity)
        map_col.addWidget(self.dispatch_map, 1)
        self.dispatch_detail = label("Select a 911 call, ambulance, or hospital.", "Accent")
        map_col.addWidget(self.dispatch_detail)
        top_split.addLayout(map_col, 3)

        calls_col = QVBoxLayout()
        calls_col.addWidget(label("Live 911 calls", "Section"))
        self.calls_table = table(("Call", "Priority", "Complaint", "Status", "Unit"), 2)
        self.calls_table.itemSelectionChanged.connect(self.on_call_selected)
        calls_col.addWidget(self.calls_table, 1)
        top_split.addLayout(calls_col, 2)
        layout.addLayout(top_split, 3)

        bottom_split = QHBoxLayout()
        fleet_col = QVBoxLayout()
        fleet_col.addWidget(label("Live ambulances", "Section"))
        self.units_table = table(("Unit", "Tier", "Status", "Speed", "Assigned", "ETA"), 4)
        self.units_table.itemSelectionChanged.connect(self.on_unit_selected)
        fleet_col.addWidget(self.units_table, 1)
        bottom_split.addLayout(fleet_col, 1)

        hosp_col = QVBoxLayout()
        hosp_col.addWidget(label("Nearby hospitals (from selected call)", "Section"))
        self.hospitals_table = table(("Hospital", "Capability", "Status", "ED / ICU", "Dist", "ETA"), 0)
        self.hospitals_table.itemSelectionChanged.connect(self.on_hospital_selected)
        hosp_col.addWidget(self.hospitals_table, 1)
        bottom_split.addLayout(hosp_col, 1)
        layout.addLayout(bottom_split, 2)

    def build_records(self) -> None:
        layout = self.page()
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter by patient ID, encounter ID, or status")
        self.filter.textChanged.connect(self.update_records)
        layout.addWidget(self.filter)
        self.saved = QListWidget()
        self.saved.currentItemChanged.connect(self.select_history)
        layout.addWidget(self.saved, 1)
        self.history_table = table(("Timestamp", "Audit action"), 1)
        layout.addWidget(self.history_table, 1)
        self.history_button = self.button("Open selected handover PDF", self.open_history)
        self.history_button.setEnabled(False)
        self.history_path = None
        layout.addWidget(self.history_button)

    def build_reports(self) -> None:
        layout = self.page()
        self.report_status = label("Generate a handover for the current encounter or select a saved record.", "Caption")
        layout.addWidget(self.report_status)
        row = QHBoxLayout()
        self.export_button = self.button("Generate handover", self.export_current, True)
        self.export_button.setEnabled(False)
        row.addWidget(self.export_button)
        self.reports_open = self.button("Open export folder", self.open_export)
        self.reports_print = self.button("Print PDF", self.print_current)
        for button in (self.reports_open, self.reports_print):
            button.setEnabled(False)
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.preview = QLabel("PDF preview will appear here.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.preview.setMargin(12)
        scroll.setWidget(self.preview)
        layout.addWidget(scroll, 1)

    def build_diagnostics(self) -> None:
        layout = self.page()
        self.refresh = self.button("Refresh diagnostics", lambda: self.worker.submit("diagnostics"), True)
        self.refresh.setEnabled(False)
        layout.addWidget(self.refresh, alignment=Qt.AlignmentFlag.AlignLeft)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)

    def build_settings(self, listen: bool) -> None:
        layout = self.page()
        settings = QGridLayout()
        settings.setVerticalSpacing(15)
        self.mic_enabled = QCheckBox("Enable wake-word listening")
        self.mic_enabled.setChecked(listen)
        self.mic_enabled.toggled.connect(lambda enabled: self.worker.submit("toggle_mic", enabled))
        self.inputs = QComboBox()
        self.inputs.addItem("Default Windows input", None)
        self.inputs.currentIndexChanged.connect(lambda: self.worker.submit("microphone", self.inputs.currentData()))
        for i, (name, value) in enumerate((
            ("Microphone", self.inputs), ("Voice capture", self.mic_enabled),
            ("Wake phrase", label(self.settings.wake_phrase)), ("Model directory", label(str(self.settings.models))),
            ("Data directory", label(str(self.settings.data))),
            ("Audio retention", label("Disabled. Captured audio is processed in memory.")),
            ("Playback", label("Half-duplex. Listening resumes after speech playback.")),
        )):
            settings.addWidget(label(name, "Caption"), i, 0)
            settings.addWidget(value, i, 1)
        settings.setColumnStretch(1, 1)
        layout.addLayout(settings)
        layout.addStretch()

    def connect_worker(self) -> None:
        worker = self.worker
        worker.state.connect(self.pipeline_state.setText)
        worker.level.connect(self.meter.setValue)
        worker.problem.connect(self.show_problem)
        worker.ready.connect(self.ready)
        worker.snapshot.connect(self.update_snapshot)
        worker.records.connect(self.update_records)
        worker.transcript.connect(self.add_transcript)
        worker.response.connect(self.assistant_reply.setText)
        worker.diagnostics.connect(self.update_diagnostics)
        worker.report.connect(self.show_report)
        worker.print_report.connect(self.print_voice)
        worker.history.connect(self.show_history)

    def ready(self, detail: dict) -> None:
        self.ready_label.setText(f"Local models ready   •   Whisper {detail['whisper']}   •   {detail['clinical']}")
        self.arm_button.setEnabled(self.mic_enabled.isChecked())
        self.mic_enabled.toggled.connect(self.arm_button.setEnabled)
        self.refresh.setEnabled(True)
        if detail["fallback"]:
            self.show_problem("Whisper started on CPU after a CUDA failure. " + detail["fallback"])

    def show_problem(self, message: str) -> None:
        self.warning.setText(message)
        self.warning.show()

    def add_transcript(self, evidence: dict) -> None:
        self.ready_label.setText(f"Local models ready   •   Whisper {evidence['device']}   •   4 local clinical models")
        timing = f"Whisper {evidence['elapsed_ms']} ms"
        if evidence.get("clinical_and_store_ms") is not None:
            timing += f"  ·  Route and store {evidence['clinical_and_store_ms']} ms"
        if evidence.get("capture_to_reply_ms") is not None:
            timing += f"  ·  Last speech frame to reply {evidence['capture_to_reply_ms']} ms"
        self.voice_log.appendPlainText(f"{evidence['device']}  |  {timing}\n{evidence['text']}\n")

    def tick(self) -> None:
        self.dispatch.step(1.0)
        self.refresh_dispatch()
        record = self.current
        if not record:
            return
        started = datetime.fromisoformat(record["started_at"])
        end = datetime.fromisoformat(record["closed_at"]) if record["closed_at"] else datetime.now(timezone.utc)
        duration = str(end - started).split(".")[0]
        self.timeline_status.setText(f"{record['patient']['id']}   •   {record['status'].capitalize()}   •   {duration}")
        if record["simulator_connected"]:
            readings = [event for event in record["events"] if event["kind"] == "device"]
            last = datetime.fromisoformat(readings[-1]["received_at"]) if readings else datetime.now(timezone.utc)
            age = max(0, round((datetime.now(timezone.utc) - last).total_seconds()))
            stale_after = max(5, self.settings.simulator_interval_seconds * 2.5)
            self.monitor_status.setText(
                f"Synthetic device connected  •  {self.settings.simulator_scenario}  •  "
                f"{'Stale' if age > stale_after else 'Latest sample'} {age}s")
        else:
            self.monitor_status.setText("Synthetic device disconnected")

    def update_snapshot(self, record) -> None:
        self.current = record
        events = record["events"] if record else []
        connected = bool(record and record["simulator_connected"])
        self.monitor_metric.setText("Connected" if connected else "Disconnected")
        self.connect_button.setText("Disconnect simulator" if connected else "Connect simulator")
        self.connect_button.setEnabled(bool(record and record["status"] != "closed"))
        self.export_button.setEnabled(bool(record or self.saved.currentItem()))
        self.encounter_metric.setText(record["patient"]["id"] if record and record["status"] != "closed" else
                                      "No open encounter")
        self.pending_metric.setText(str(sum(item["verification"] in PENDING for item in events)))
        def display(item):
            return clinical_clock(item), item["kind"].capitalize(), describe(item), item["verification"].capitalize()

        documented = [item for item in events if item["kind"] != "device"]
        fill_table(self.recent, [display(item) for item in reversed(documented[-8:])])
        selected = self.timeline.item(self.timeline.currentRow(), 0)
        selected_id = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        ordered = sorted(documented, key=timeline_order)
        self.timeline.blockSignals(True)
        fill_table(self.timeline, [display(item) for item in ordered])
        self.timeline.clearSelection()
        for index, item in enumerate(ordered):
            self.timeline.item(index, 0).setData(Qt.ItemDataRole.UserRole, item["id"])
            if item["id"] == selected_id:
                self.timeline.selectRow(index)
        self.timeline.blockSignals(False)
        self.inspect_event()
        source_id = record["utterances"][-1]["id"] if record and record["utterances"] else None
        entity_rows = sorted({(part["kind"].capitalize(), part["label"], part["text"])
                              for item in events if source_id and item["utterance_id"] == source_id
                              for part in item.get("entities", ())})
        fill_table(self.voice_entities, entity_rows)
        latest = {}
        history = []
        for event in (item for item in events if item["kind"] == "device"):
            value = event["fields"]["value"]
            reading = f"{value} {event['fields']['unit']}" if value is not None else "Unavailable"
            time = local_clock(event["clinical_time"])
            latest[event["label"]] = (event["label"], reading, time,
                                       event["simulation"]["signal_quality"].capitalize(), "SIMULATED")
            history.append((time, event["label"], reading, "SIMULATED"))
        fill_table(self.device_table, list(latest.values()))
        fill_table(self.device_history, list(reversed(history)))
        self.update_trace()
        self.tick()

    def inspect_event(self) -> None:
        selected = self.timeline.item(self.timeline.currentRow(), 0)
        event_id = selected.data(Qt.ItemDataRole.UserRole) if selected and self.timeline.selectedItems() else None
        record = self.current or {}
        event = next((item for item in record.get("events", []) if item["id"] == event_id), None)
        if not event:
            self.evidence_panel.clear()
            return
        utterance = next((item for item in record.get("utterances", []) if item["id"] == event["utterance_id"]), {})
        evidence = {
            "utterance": utterance.get("transcript"),
            "model_entities": event.get("entities", []),
            "event": {key: event.get(key) for key in ("label", "kind", "assertion", "reported_by", "fields", "span",
                                                     "assertion_span", "time_source", "relationships", "unresolved",
                                                     "documentation_quality", "verification")},
        }
        self.evidence_panel.setPlainText(json.dumps(evidence, indent=2, ensure_ascii=False))

    def toggle_cad_feed(self) -> None:
        self.dispatch.running = not self.dispatch.running
        self.cad_toggle.setText("Pause CAD feed" if self.dispatch.running else "Resume CAD feed")

    def simulate_911_call(self) -> None:
        call = self.dispatch.add_incoming_call()
        self.selected_call_id = call.call_id
        self.refresh_dispatch()

    def dispatch_selected_call(self) -> None:
        if not self.selected_call_id:
            return
        result = self.dispatch.dispatch_nearest(self.selected_call_id)
        if result:
            unit, hospital = result
            self.selected_unit_id = unit.unit_id
            self.selected_hospital_id = hospital.hospital_id
        else:
            self.show_problem("No available ambulance unit or open call selected to dispatch.")
        self.refresh_dispatch()

    def route_to_selected_hospital(self) -> None:
        if self.selected_call_id and self.selected_hospital_id:
            if not self.dispatch.assign_hospital(self.selected_call_id, self.selected_hospital_id):
                self.show_problem("Selected hospital is on divert or no active call is selected.")
        self.refresh_dispatch()

    def clear_selected_call(self) -> None:
        if self.selected_call_id:
            self.dispatch.clear_call(self.selected_call_id)
        self.refresh_dispatch()

    def select_map_entity(self, kind: str, identifier: str) -> None:
        if kind == "call":
            self.selected_call_id = identifier
        elif kind == "unit":
            self.selected_unit_id = identifier
            if (unit := self.dispatch.find_unit(identifier)) and unit.assigned_call_id:
                self.selected_call_id = unit.assigned_call_id
        elif kind == "hospital":
            self.selected_hospital_id = identifier
        self.refresh_dispatch()

    def on_call_selected(self) -> None:
        item = self.calls_table.item(self.calls_table.currentRow(), 0)
        if item and self.calls_table.selectedItems():
            self.selected_call_id = item.data(Qt.ItemDataRole.UserRole)
            self.refresh_dispatch()

    def on_unit_selected(self) -> None:
        item = self.units_table.item(self.units_table.currentRow(), 0)
        if item and self.units_table.selectedItems():
            self.selected_unit_id = item.data(Qt.ItemDataRole.UserRole)
            self.refresh_dispatch()

    def on_hospital_selected(self) -> None:
        item = self.hospitals_table.item(self.hospitals_table.currentRow(), 0)
        if item and self.hospitals_table.selectedItems():
            self.selected_hospital_id = item.data(Qt.ItemDataRole.UserRole)
            self.refresh_dispatch()

    @staticmethod
    def _sync_table_selection(widget: QTableWidget, ids: list[str], selected_id: str | None) -> None:
        widget.blockSignals(True)
        widget.clearSelection()
        for row, identifier in enumerate(ids):
            widget.item(row, 0).setData(Qt.ItemDataRole.UserRole, identifier)
            if identifier == selected_id:
                widget.selectRow(row)
        widget.blockSignals(False)

    def refresh_dispatch(self) -> None:
        active_calls = [c for c in self.dispatch.calls if c.status != "Cleared"]
        if not self.dispatch.find_call(self.selected_call_id) or (
                self.dispatch.find_call(self.selected_call_id).status == "Cleared"):
            self.selected_call_id = active_calls[0].call_id if active_calls else None
        available = sum(u.status == "Available" for u in self.dispatch.ambulances)
        busy_units = len(self.dispatch.ambulances) - available
        open_hospitals = sum(h.status != "Divert" for h in self.dispatch.hospitals)
        self.cad_calls_metric.setText(str(len(active_calls)))
        self.cad_available_metric.setText(str(available))
        self.cad_active_metric.setText(str(busy_units))
        self.cad_hospitals_metric.setText(str(open_hospitals))

        self.calls_table.blockSignals(True)
        fill_table(self.calls_table, [
            (c.call_id, c.priority, f"{c.complaint} · {c.location}", c.status, c.assigned_unit_id or "Unassigned")
            for c in active_calls
        ])
        self._sync_table_selection(self.calls_table, [c.call_id for c in active_calls], self.selected_call_id)

        self.units_table.blockSignals(True)
        fill_table(self.units_table, [
            (u.unit_id, u.tier, u.status, f"{round(u.speed_kmh)} km/h",
             u.assigned_call_id or "Station patrol",
             f"{eta} min" if (eta := self.dispatch.unit_eta_minutes(u)) is not None else "—")
            for u in self.dispatch.ambulances
        ])
        self._sync_table_selection(self.units_table, [u.unit_id for u in self.dispatch.ambulances], self.selected_unit_id)

        ref_call = self.dispatch.find_call(self.selected_call_id)
        ref_unit = self.dispatch.find_unit(self.selected_unit_id)
        ref_lat = ref_call.lat if ref_call else (ref_unit.lat if ref_unit else 17.440)
        ref_lon = ref_call.lon if ref_call else (ref_unit.lon if ref_unit else 78.385)
        ranked = self.dispatch.nearby_hospitals(ref_lat, ref_lon)

        self.hospitals_table.blockSignals(True)
        fill_table(self.hospitals_table, [
            (h.name, h.capability, h.status, f"{h.ed_beds_free} / {h.icu_beds_free}", f"{dist:.1f} km", f"{eta} min")
            for h, dist, eta in ranked
        ])
        self._sync_table_selection(self.hospitals_table, [h.hospital_id for h, _, _ in ranked], self.selected_hospital_id)

        if ref_call:
            nearest_h, nearest_km, nearest_eta = ranked[0]
            hosp_name = (self.dispatch.find_hospital(ref_call.hospital_id) or nearest_h).name
            self.dispatch_detail.setText(
                f"{ref_call.call_id} ({ref_call.priority})  •  {ref_call.location}  •  "
                f"Unit: {ref_call.assigned_unit_id or 'None'}  •  Dest: {hosp_name} ({nearest_km:.1f} km, ~{nearest_eta} min)"
            )
        else:
            self.dispatch_detail.setText("No active 911 calls in queue. Click 'Simulate 911 call' to test dispatch.")
        self.dispatch_map.set_state(self.dispatch, self.selected_call_id, self.selected_unit_id, self.selected_hospital_id)

    def update_trace(self) -> None:
        events = self.current["events"] if self.current else []
        name = self.graph_metric.currentText()
        self.trace.set_samples([event for event in events if event["kind"] == "device" and event["label"] == name])

    def update_records(self, incoming) -> None:
        if isinstance(incoming, list):
            if incoming == self.record_list:
                return
            self.record_list = incoming
        current = self.saved.currentItem()
        selected = current.data(Qt.ItemDataRole.UserRole) if current else None
        self.saved.clear()
        search = self.filter.text().casefold().strip()
        for record in self.record_list:
            text = f"{record['patient']['id']}   •   {record['status'].capitalize()}   •   {local_clock(record['started_at'])}"
            if search and search not in (text + record["id"]).casefold():
                continue
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, record["id"])
            self.saved.addItem(item)
            if record["id"] == selected:
                self.saved.setCurrentItem(item)

    def select_history(self, item, previous) -> None:
        self.history_button.setEnabled(False)
        self.history_path = None
        if item:
            self.worker.submit("history", item.data(Qt.ItemDataRole.UserRole))
            self.export_button.setEnabled(True)
        else:
            fill_table(self.history_table, [])
            self.export_button.setEnabled(bool(self.current))

    def show_history(self, record: dict, audit: list, path) -> None:
        item = self.saved.currentItem()
        if item and item.data(Qt.ItemDataRole.UserRole) == record["id"]:
            fill_table(self.history_table, [(local_clock(event["at"]), event["action"].replace("_", " "))
                                            for event in reversed(audit)])
            self.history_path = path
            self.history_button.setEnabled(bool(path))

    def toggle_simulator(self) -> None:
        if self.current:
            self.worker.submit("simulator", not self.current["simulator_connected"])

    def update_diagnostics(self, payload: dict) -> None:
        self.details.setPlainText(json.dumps(payload, indent=2, ensure_ascii=False))
        if self.inputs.count() == 1:
            for device in payload.get("audio_inputs", []):
                self.inputs.addItem(f"{device['name']}  •  {device['api']}", device["index"])

    def export_current(self) -> None:
        selected = self.saved.currentItem()
        self.worker.submit("export", selected.data(Qt.ItemDataRole.UserRole) if selected else None)

    def show_report(self, export) -> None:
        self.latest_path = export.folder / "handover.pdf"
        self.report_status.setText(f"{export.status}   •   {export.report_id}")
        try:
            image = pdf_image(self.latest_path)
            self.preview.setPixmap(QPixmap.fromImage(image))
        except (ImportError, OSError, RuntimeError) as error:
            self.preview.setText(f"Preview unavailable. The PDF is in the export folder. {error}")
        self.reports_open.setEnabled(True)
        self.reports_print.setEnabled(True)

    def open_export(self) -> None:
        if self.latest_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.latest_path.parent)))

    def open_history(self) -> None:
        if self.history_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.history_path)))

    def print_current(self) -> None:
        if self.latest_path:
            self.report_status.setText(self.print_pdf(self.latest_path))

    def print_voice(self, path: str) -> None:
        self.worker.submit("print_result", self.print_pdf(Path(path)))

    @staticmethod
    def print_pdf(path: Path) -> str:
        device = QPrinterInfo.defaultPrinter()
        if device.isNull():
            return "No default Windows printer is available. The handover PDF was saved locally."
        try:
            printer = QPrinter(device, QPrinter.PrinterMode.HighResolution)
            printer.setDocName("SecVerse handover")
            if not paint_print_job(path, printer):
                return "The printer reported a failure. The PDF was saved locally."
            return "Handover submitted to the default Windows printer."
        except (ImportError, OSError, RuntimeError) as error:
            return f"Printing failed. The PDF was saved locally. {error}"

    def closeEvent(self, event: QCloseEvent) -> None:
        self.worker.stop.set()
        if self.worker.isRunning():
            self.setEnabled(False)
            self.pipeline_state.setText("Finishing local work")
            event.ignore()
            QTimer.singleShot(250, self.close)
        else:
            event.accept()
