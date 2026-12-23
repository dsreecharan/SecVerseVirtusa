from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QPointF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QImage, QPageSize, QPainter, QPen, QPixmap
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QSplitter, QStackedWidget, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.dispatch import DispatchCenter
from app.encounters import PENDING, describe
from app.exchange import (
    RECEIVING_HOSPITALS,
    ExchangeService,
    create_jury_demo_encounters,
    get_hospital,
)
from app.map_services import nominatim_search, osrm_driving_route, overpass_nearby_hospitals
from app.map_widget import LiveMapWidget
from app.reporting import clinical_clock, timeline_order
from app.settings import Settings
from app.storage import Store
from app.worker import Worker

PAGES = ("Overview", "Encounter timeline", "Voice intelligence", "Vitals & monitor",
         "Operator dispatch", "Hospital exchange", "Patient records", "Reports & export",
         "System diagnostics", "Settings")
STYLE = """
QWidget { background: #0E1722; color: #E2ECF5; font-family: 'Segoe UI'; font-size: 13.5px; }
QLabel#Brand { color: #F4F9FD; font-size: 23px; font-weight: 700; letter-spacing: 0.3px; }
QLabel#Subtitle, QLabel#Caption { color: #8FA5BC; font-size: 12.5px; }
QLabel#Heading { font-size: 24px; font-weight: 700; color: #F4F9FD; }
QLabel#Section { font-size: 14.5px; font-weight: 650; color: #E8F1F8; }
QLabel#Metric { font-size: 21px; font-weight: 700; color: #F4F9FD; }
QLabel#ChipValue { font-size: 17px; font-weight: 700; color: #F4F9FD; }
QLabel#Accent { color: #75E0CD; font-weight: 600; }
QLabel#Status { color: #75E0CD; padding: 7px 12px; background: #162B34; border: 1px solid #264B55; border-radius: 7px; font-weight: 600; }
QLabel#Warning { color: #FFC484; background: #2B2219; border: 1px solid #594127; border-radius: 6px; padding: 7px 11px; }
QFrame#Sidebar { background: #09111B; border-right: 1px solid #1E2E42; }
QFrame#Sidebar QLabel { background: transparent; }
QFrame#Card { background: #152232; border: 1px solid #25384E; border-radius: 10px; }
QFrame#Card QLabel { background: transparent; }
QFrame#Chip { background: #152232; border: 1px solid #25384E; border-radius: 8px; }
QFrame#Chip QLabel { background: transparent; }
QListWidget#Navigation { background: transparent; border: 0; outline: 0; }
QListWidget::item { padding: 9px 12px; border-radius: 6px; border-left: 3px solid transparent; }
QListWidget::item:hover { background: #132132; }
QListWidget::item:selected { background: #16303B; color: #8EF0DC; border-left: 3px solid #59D5BE; font-weight: 600; }
QListWidget#Navigation::item { margin: 2px 0; }
QTableWidget, QListWidget, QPlainTextEdit, QScrollArea {
    background: #121E2D; border: 1px solid #25384E; border-radius: 8px; }
QTableWidget { gridline-color: #203145; alternate-background-color: #162436; selection-background-color: #1C3D4D; }
QTableWidget::item { padding: 6px 8px; }
QHeaderView::section { background: #1A2A3D; color: #AEBFD1; padding: 8px 10px; border: 0; border-bottom: 1px solid #283C52; font-weight: 600; }
QLineEdit, QComboBox {
    background: #132030; border: 1px solid #324961; border-radius: 7px; padding: 7px 10px; min-height: 20px; }
QLineEdit:focus, QComboBox:focus { border: 1px solid #59D5BE; }
QComboBox::drop-down { border: 0; width: 24px; }
QComboBox QAbstractItemView {
    background: #132030; color: #E2ECF5; border: 1px solid #3B5269; border-radius: 6px;
    selection-background-color: #1C3D4D; selection-color: #93F2DF; outline: 0; padding: 4px;
}
QPushButton {
    background: #1D2E42; border: 1px solid #344C66; border-radius: 7px; padding: 7px 13px; font-weight: 500; }
QPushButton:hover { background: #263C55; border-color: #4B6B8C; }
QPushButton#Primary { background: #1E8275; border-color: #2AA393; color: white; font-weight: 650; }
QPushButton#Primary:hover { background: #249A8B; border-color: #59D5BE; }
QPushButton#Danger { background: #3D1F28; border-color: #703343; color: #FFB3BE; }
QPushButton#Danger:hover { background: #522935; border-color: #9B4459; }
QPushButton:disabled { color: #677A8E; background: #141F2C; border-color: #223142; }
QTabWidget::pane { border: 1px solid #25384E; border-radius: 8px; background: #121E2D; top: -1px; }
QTabBar::tab {
    background: #152232; color: #9BB0C4; border: 1px solid #25384E; border-bottom: 0;
    padding: 7px 14px; margin-right: 4px; border-top-left-radius: 7px; border-top-right-radius: 7px; font-weight: 600;
}
QTabBar::tab:selected { background: #1D3546; color: #8EF0DC; border-color: #36566E; }
QSplitter::handle { background: #1D2C3E; border-radius: 2px; }
QSplitter::handle:hover { background: #355873; }
QProgressBar { background: #203145; border: 0; border-radius: 5px; min-height: 10px; max-height: 10px; }
QProgressBar::chunk { background: #59D5BE; border-radius: 5px; }
QScrollBar:vertical { background: #0E1722; width: 9px; margin: 2px; border-radius: 4px; }
QScrollBar::handle:vertical { background: #2E445C; min-height: 24px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: #466587; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: #0E1722; height: 9px; margin: 2px; border-radius: 4px; }
QScrollBar::handle:horizontal { background: #2E445C; min-width: 24px; border-radius: 4px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
"""


def chip(title: str, text: str) -> tuple[QFrame, QLabel]:
    card = QFrame()
    card.setObjectName("Chip")
    row = QHBoxLayout(card)
    row.setContentsMargins(13, 8, 13, 8)
    row.setSpacing(10)
    row.addWidget(label(title, "Caption"))
    row.addStretch()
    value = label(text, "ChipValue")
    row.addWidget(value)
    return card, value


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
            if value in {"Confirmed", "SIMULATED", "Reviewed", "Available", "Open", "Acknowledged", "Approved"}:
                item.setForeground(QColor("#7FE5CE"))
            elif value in {"Pending", "Deferred", "Unconfirmed", "Busy", "On Scene", "P2 Urgent",
                           "Dispatched", "Retry scheduled", "Requested"}:
                item.setForeground(QColor("#FFC484"))
            elif value in {"P1 Critical", "Divert", "Queued"}:
                item.setForeground(QColor("#FF8585"))
            elif value in {"En Route", "Transporting", "Uploaded to relay", "Retrieved by hospital"}:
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


class Window(QMainWindow):
    _map_search_done = Signal(object)
    _hospitals_done = Signal(object)
    _route_done = Signal(str, str, object)

    def __init__(self, settings: Settings, listen: bool = True, demonstration: bool = False,
                 start_worker: bool = True):
        super().__init__()
        self.settings = settings
        self.live_map_network = start_worker
        self.map_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="map-api")
        self.current = None
        self.record_list = []
        self.latest_path = None
        self.dispatch = DispatchCenter.demo()
        self.exchange = ExchangeService(Store(settings.data), settings.data)
        self.selected_package_id: str | None = None
        self.selected_call_id = self.dispatch.calls[1].call_id
        self.selected_unit_id = self.dispatch.ambulances[0].unit_id
        self.selected_hospital_id = self.dispatch.hospitals[0].hospital_id
        self.worker = Worker(settings, listen, demonstration)
        self.setWindowTitle("SecVerse Edge — Clinical Command Center")
        self.resize(1200, 770)
        self.setMinimumSize(940, 650)
        self.setStyleSheet(STYLE)
        self._map_search_done.connect(self._on_map_search_result)
        self._hospitals_done.connect(self._on_hospitals_result)
        self._route_done.connect(self._on_route_result)
        self.build(listen, demonstration)
        self.connect_worker()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        if start_worker:
            self.worker.start()
            self._fetch_active_routes()
            self.load_real_hospitals()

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
        self.build_exchange()
        self.build_records()
        self.build_reports()
        self.build_diagnostics()
        self.build_settings(listen)
        self.refresh_dispatch()
        self.refresh_exchange()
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
        self.guidance = label(f'Say “{self.settings.wake_phrase}, start a new encounter” or use manual controls below.', "Accent")
        layout.addWidget(self.guidance)
        controls = QHBoxLayout()
        self.start_encounter_btn = self.button("Start new encounter", lambda: self.submit_manual("start a new encounter"), True)
        self.pause_encounter_btn = self.button("Pause", self.toggle_pause_encounter)
        self.summary_btn = self.button("Patient summary", lambda: self.submit_manual("give me a patient summary"))
        self.close_encounter_btn = self.button("Close encounter", self.handle_close_button)
        self.cancel_close_btn = self.button("Cancel close", lambda: self.submit_manual("cancel close"))
        self.cancel_close_btn.hide()
        for btn in (self.start_encounter_btn, self.pause_encounter_btn, self.summary_btn,
                    self.close_encounter_btn, self.cancel_close_btn):
            btn.setEnabled(False)
            controls.addWidget(btn)
        controls.addStretch()
        layout.addLayout(controls)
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
        actions = QHBoxLayout()
        self.evidence_toggle = QPushButton("Show raw evidence")
        self.evidence_toggle.setCheckable(True)
        self.timeline_read_btn = self.button("Read back", lambda: self.review_selected("read", True))
        self.timeline_confirm_btn = self.button("Confirm", lambda: self.review_selected("confirm", False), True)
        self.timeline_reject_btn = self.button("Reject", lambda: self.review_selected("reject", False))
        self.timeline_defer_btn = self.button("Skip / Defer", lambda: self.review_selected("defer", False))
        self.timeline_edit_btn = self.button("Edit entry", self.edit_selected_entry)
        actions.addWidget(self.evidence_toggle)
        actions.addStretch()
        for btn in (self.timeline_read_btn, self.timeline_confirm_btn, self.timeline_reject_btn,
                    self.timeline_defer_btn, self.timeline_edit_btn):
            btn.setEnabled(False)
            actions.addWidget(btn)
        layout.addLayout(actions)
        self.evidence_panel = QPlainTextEdit()
        self.evidence_panel.setReadOnly(True)
        self.evidence_panel.setMaximumHeight(210)
        self.evidence_panel.setPlaceholderText("Select a clinical entry to examine its evidence.")
        self.evidence_panel.hide()
        self.evidence_toggle.toggled.connect(self.evidence_panel.setVisible)
        self.timeline.itemSelectionChanged.connect(self.inspect_event)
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
        manual_bar = QHBoxLayout()
        self.manual_input = QLineEdit()
        self.manual_input.setPlaceholderText(
            "Type a command or clinical note (e.g., 'Please open a fresh patient chart', 'Incident. Patient fell...') and press Enter"
        )
        self.manual_input.returnPressed.connect(self.send_manual_input)
        self.manual_send_btn = self.button("Send", self.send_manual_input, True)
        self.manual_send_btn.setEnabled(False)
        manual_bar.addWidget(self.manual_input, 1)
        manual_bar.addWidget(self.manual_send_btn)
        if demonstration:
            self.tts_sample_btn = self.button(
                "Speak & transcribe", lambda: self.worker.submit("sample", self.manual_input.text())
            )
            self.tts_sample_btn.setEnabled(False)
            manual_bar.addWidget(self.tts_sample_btn)
        layout.addLayout(manual_bar)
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
        layout.addWidget(label("Documented vitals (voice)", "Section"))
        self.documented_vitals = table(("Time", "Vital", "Measurement", "Status", "Verification"), 2)
        layout.addWidget(self.documented_vitals)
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
        kpis.setSpacing(10)
        for name, title, value in (
            ("cad_calls", "Live 911 calls", "0"),
            ("cad_available", "Units available", "0"),
            ("cad_active", "Units active", "0"),
            ("cad_hospitals", "Open hospitals", "0"),
        ):
            card, metric = chip(title, value)
            setattr(self, name + "_metric", metric)
            kpis.addWidget(card, 1)
        layout.addLayout(kpis)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.map_search = QLineEdit()
        self.map_search.setPlaceholderText("Search city, area, or hospital (e.g., Madhapur, Bengaluru, Austin)")
        self.map_search.returnPressed.connect(self.search_map_location)
        toolbar.addWidget(self.map_search, 1)
        self.map_search_btn = self.button("Search", self.search_map_location)
        self.cad_hospitals_btn = self.button("Refresh hospitals", self.load_real_hospitals)
        self.cad_toggle = self.button("Pause CAD", self.toggle_cad_feed)
        self.cad_new_call = self.button("+ 911 Call", self.simulate_911_call)
        for btn in (self.map_search_btn, self.cad_hospitals_btn, self.cad_toggle, self.cad_new_call):
            toolbar.addWidget(btn)
        layout.addLayout(toolbar)

        main_split = QSplitter(Qt.Orientation.Horizontal)
        main_split.setChildrenCollapsible(False)

        left_split = QSplitter(Qt.Orientation.Vertical)
        left_split.setChildrenCollapsible(False)
        self.dispatch_map = LiveMapWidget(self.settings.data / "map_tiles", live_network=self.live_map_network)
        self.dispatch_map.selected.connect(self.select_map_entity)
        left_split.addWidget(self.dispatch_map)

        self.dispatch_tabs = QTabWidget()
        self.units_table = table(("Unit", "Tier", "Status", "Speed", "Assigned", "ETA"), 4)
        self.units_table.itemSelectionChanged.connect(self.on_unit_selected)
        self.dispatch_tabs.addTab(self.units_table, "Live Ambulances")

        self.hospitals_table = table(("Hospital", "Capability", "Status", "ED / ICU", "Dist", "ETA"), 0)
        self.hospitals_table.itemSelectionChanged.connect(self.on_hospital_selected)
        self.dispatch_tabs.addTab(self.hospitals_table, "Nearby Hospitals")
        left_split.addWidget(self.dispatch_tabs)
        left_split.setStretchFactor(0, 3)
        left_split.setStretchFactor(1, 2)
        left_split.setSizes([360, 190])
        main_split.addWidget(left_split)

        right_pane = QWidget()
        right_col = QVBoxLayout(right_pane)
        right_col.setContentsMargins(6, 0, 0, 0)
        right_col.setSpacing(10)

        incident_card = QFrame()
        incident_card.setObjectName("Card")
        inc_layout = QVBoxLayout(incident_card)
        inc_layout.setContentsMargins(14, 12, 14, 12)
        inc_layout.setSpacing(9)
        inc_layout.addWidget(label("Selected incident & routing", "Caption"))
        self.dispatch_detail = label("Select a 911 call, ambulance, or hospital.", "Accent")
        inc_layout.addWidget(self.dispatch_detail)
        inc_actions = QHBoxLayout()
        inc_actions.setSpacing(8)
        self.cad_dispatch_btn = self.button("Dispatch nearest", self.dispatch_selected_call, True)
        self.cad_route_btn = self.button("Route hospital", self.route_to_selected_hospital)
        self.cad_clear_btn = self.button("Clear", self.clear_selected_call)
        self.cad_clear_btn.setObjectName("Danger")
        for btn in (self.cad_dispatch_btn, self.cad_route_btn, self.cad_clear_btn):
            inc_actions.addWidget(btn)
        inc_layout.addLayout(inc_actions)
        right_col.addWidget(incident_card)

        right_col.addWidget(label("Live 911 calls", "Section"))
        self.calls_table = table(("Call", "Priority", "Incident & Location", "Status", "Unit"), 2)
        self.calls_table.itemSelectionChanged.connect(self.on_call_selected)
        right_col.addWidget(self.calls_table, 1)
        main_split.addWidget(right_pane)

        main_split.setStretchFactor(0, 3)
        main_split.setStretchFactor(1, 2)
        main_split.setSizes([600, 370])
        layout.addWidget(main_split, 1)

    def build_exchange(self) -> None:
        layout = self.page()
        flow = QFrame()
        flow.setObjectName("Chip")
        flow_row = QHBoxLayout(flow)
        flow_row.setContentsMargins(13, 8, 13, 8)
        self.exch_banner = label(
            "Ambulance Encrypted Outbox  →  Local Relay (Simulated Consent)  →  Selected Receiving Hospital", "Accent"
        )
        flow_row.addWidget(self.exch_banner, 1)
        self.exch_demo_btn = self.button("Create 2 jury demo encounters", self.create_demo_exchange_encounters)
        flow_row.addWidget(self.exch_demo_btn)
        layout.addWidget(flow)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.exch_encounter = QComboBox()
        self.exch_hospital = QComboBox()
        for hosp in RECEIVING_HOSPITALS:
            self.exch_hospital.addItem(f"{hosp.name} ({hosp.system_name} · {hosp.badge})", hosp.hospital_id)
        self.exch_send_btn = self.button("Queue & send to relay", self.queue_exchange_handover, True)
        self.exch_offline_chk = QCheckBox("Relay offline")
        self.exch_offline_chk.toggled.connect(self.toggle_relay_online)
        self.exch_retry_btn = self.button("Retry pending", self.retry_exchange_outbox)
        controls.addWidget(self.exch_encounter, 2)
        controls.addWidget(self.exch_hospital, 2)
        controls.addWidget(self.exch_send_btn)
        controls.addWidget(self.exch_offline_chk)
        controls.addWidget(self.exch_retry_btn)
        layout.addLayout(controls)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)

        left_pane = QWidget()
        left_col = QVBoxLayout(left_pane)
        left_col.setContentsMargins(0, 0, 6, 0)
        left_col.addWidget(label("Encrypted local outbox & delivery receipts", "Section"))
        self.exch_table = table(
            ("Pkg", "Ver", "Patient", "Hospital", "State", "Consent", "Relay Receipt", "Hospital Chart Ref"), 3
        )
        self.exch_table.itemSelectionChanged.connect(self.on_exchange_selected)
        left_col.addWidget(self.exch_table, 1)
        split.addWidget(left_pane)

        right_pane = QWidget()
        right_col = QVBoxLayout(right_pane)
        right_col.setContentsMargins(6, 0, 0, 0)
        right_col.setSpacing(10)

        portal = QFrame()
        portal.setObjectName("Card")
        p_layout = QVBoxLayout(portal)
        p_layout.setContentsMargins(14, 12, 14, 12)
        p_layout.setSpacing(8)
        p_layout.addWidget(label("Receiving hospital portal & consent simulator", "Caption"))
        self.exch_portal_status = label("Select a queued handover package to inspect or simulate hospital pull.", "Accent")
        p_layout.addWidget(self.exch_portal_status)

        step_row = QHBoxLayout()
        self.exch_req_btn = self.button("1. Hospital requests", self.exchange_request_pull)
        self.exch_consent_btn = self.button("2. Approve consent", self.exchange_approve_consent)
        self.exch_ack_btn = self.button("3. Retrieve & import / file", self.exchange_retrieve_and_ack, True)
        for btn in (self.exch_req_btn, self.exch_consent_btn, self.exch_ack_btn):
            btn.setEnabled(False)
            step_row.addWidget(btn)
        p_layout.addLayout(step_row)

        ref_row = QHBoxLayout()
        self.exch_manual_ref = QLineEdit()
        self.exch_manual_ref.setPlaceholderText("Optional local hospital chart / PDF filing ref (e.g. HMIS-PDF-4029)")
        self.exch_pdf_btn = self.button("Open handover PDF", self.open_exchange_pdf)
        self.exch_pdf_btn.setEnabled(False)
        ref_row.addWidget(self.exch_manual_ref, 1)
        ref_row.addWidget(self.exch_pdf_btn)
        p_layout.addLayout(ref_row)
        right_col.addWidget(portal)

        self.exch_tabs = QTabWidget()
        self.exch_fhir_view = QPlainTextEdit()
        self.exch_fhir_view.setReadOnly(True)
        self.exch_fhir_view.setPlaceholderText("FHIR R4 Document Bundle (Composition first) will appear here.")
        self.exch_tabs.addTab(self.exch_fhir_view, "FHIR R4 Document (Composition)")

        self.exch_receipt_view = QPlainTextEdit()
        self.exch_receipt_view.setReadOnly(True)
        self.exch_receipt_view.setPlaceholderText("Hospital import summary, manual PDF receipt, and privacy audit.")
        self.exch_tabs.addTab(self.exch_receipt_view, "Hospital Receipt & Privacy")
        right_col.addWidget(self.exch_tabs, 1)
        split.addWidget(right_pane)

        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([560, 420])
        layout.addWidget(split, 1)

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
        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(22, 20, 22, 20)
        settings = QGridLayout()
        settings.setHorizontalSpacing(22)
        settings.setVerticalSpacing(14)
        self.mic_enabled = QCheckBox("Enable wake-word listening")
        self.mic_enabled.setChecked(listen)
        self.mic_enabled.toggled.connect(lambda enabled: self.worker.submit("toggle_mic", enabled))
        self.inputs = QComboBox()
        self.inputs.addItem("Default Windows input", None)
        self.inputs.currentIndexChanged.connect(lambda: self.worker.submit("microphone", self.inputs.currentData()))
        self.outputs = QComboBox()
        self.outputs.addItem("Default Windows output", None)
        self.outputs.currentIndexChanged.connect(lambda: self.worker.submit("speaker", self.outputs.currentData()))
        self.refresh_devices_btn = self.button("Refresh Windows audio devices", lambda: self.worker.submit("diagnostics"))
        for i, (name, value) in enumerate((
            ("Microphone", self.inputs), ("Speaker output", self.outputs), ("Audio devices", self.refresh_devices_btn),
            ("Voice capture", self.mic_enabled),
            ("Wake phrase", label(self.settings.wake_phrase)), ("Model directory", label(str(self.settings.models))),
            ("Data directory", label(str(self.settings.data))),
            ("Audio retention", label("Disabled. Captured audio is processed in memory.")),
            ("Playback", label("Half-duplex. Listening resumes after speech playback.")),
        )):
            settings.addWidget(label(name, "Caption"), i, 0)
            settings.addWidget(value, i, 1)
        settings.setColumnStretch(1, 1)
        card_layout.addLayout(settings)
        layout.addWidget(card)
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
        self.manual_send_btn.setEnabled(True)
        if hasattr(self, "tts_sample_btn"):
            self.tts_sample_btn.setEnabled(True)
        self._refresh_manual_controls()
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
        if record and record["status"] != "closed":
            self.encounter_metric.setText(f"{record['patient']['id']}  •  {local_clock(record['started_at'])}")
        else:
            self.encounter_metric.setText("No open encounter")
        self.pending_metric.setText(str(sum(item["verification"] in PENDING for item in events)))
        utterances = {item["id"]: item for item in record.get("utterances", ())} if record else {}

        def entry_clock(item):
            if item.get("clinical_time") or item.get("time_expression"):
                return clinical_clock(item)
            spoken_at = utterances.get(item.get("utterance_id"), {}).get("captured_at") or item.get("created_at")
            return f"{local_clock(spoken_at)} (narration)" if spoken_at else "Time unknown"

        def display(item):
            return entry_clock(item), item["kind"].capitalize(), describe(item), item["verification"].capitalize()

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
        vital_rows = [
            (
                entry_clock(item),
                item["label"],
                " ".join(str(item["fields"][k]) for k in ("value", "unit") if k in item["fields"]) or item["text"],
                item["assertion"].capitalize(),
                item["verification"].capitalize(),
            )
            for item in documented if item["kind"] == "vital"
        ]
        fill_table(self.documented_vitals, list(reversed(vital_rows)))
        fill_table(self.device_history, list(reversed(history)))
        self._refresh_manual_controls()
        self.update_trace()
        self.tick()

    def _refresh_manual_controls(self) -> None:
        ready = hasattr(self.worker, "service") or self.refresh.isEnabled()
        record = self.current
        open_enc = bool(record and record["status"] != "closed")
        paused = bool(record and record["status"] == "paused")
        closing = bool(record and record.get("close_requested"))
        events = record["events"] if record else []
        has_pending = any(item["verification"] in PENDING for item in events)
        self.start_encounter_btn.setEnabled(ready and not open_enc)
        self.pause_encounter_btn.setEnabled(ready and open_enc and not closing)
        self.pause_encounter_btn.setText("Resume" if paused else "Pause")
        self.summary_btn.setEnabled(ready and open_enc)
        self.close_encounter_btn.setEnabled(ready and open_enc)
        self.close_encounter_btn.setText("Confirm close" if closing else "Close encounter")
        self.cancel_close_btn.setVisible(closing)
        self.cancel_close_btn.setEnabled(ready and closing)
        for btn in (self.timeline_read_btn, self.timeline_confirm_btn, self.timeline_reject_btn, self.timeline_defer_btn):
            btn.setEnabled(ready and open_enc and has_pending)
        selected_row = self.timeline.item(self.timeline.currentRow(), 0)
        selected_id = selected_row.data(Qt.ItemDataRole.UserRole) if selected_row and self.timeline.selectedItems() else None
        editable = any(
            item["id"] == selected_id and item["verification"] not in {"rejected", "superseded"}
            for item in events if item["kind"] != "device"
        )
        self.timeline_edit_btn.setEnabled(ready and open_enc and editable)

    def submit_manual(self, text: str) -> None:
        if text.strip():
            self.worker.submit("manual_text", text.strip())

    def send_manual_input(self) -> None:
        text = self.manual_input.text().strip()
        if text:
            self.manual_input.clear()
            self.submit_manual(text)

    def toggle_pause_encounter(self) -> None:
        paused = bool(self.current and self.current["status"] == "paused")
        self.submit_manual("resume documentation" if paused else "pause documentation")

    def handle_close_button(self) -> None:
        closing = bool(self.current and self.current.get("close_requested"))
        self.submit_manual("confirm close" if closing else "close encounter")

    def review_selected(self, intent: str, speak_reply: bool) -> None:
        selected = self.timeline.item(self.timeline.currentRow(), 0)
        event_id = selected.data(Qt.ItemDataRole.UserRole) if selected and self.timeline.selectedItems() else None
        self.worker.submit("manual_review", (event_id, intent, speak_reply))

    def edit_selected_entry(self) -> None:
        selected = self.timeline.item(self.timeline.currentRow(), 0)
        event_id = selected.data(Qt.ItemDataRole.UserRole) if selected and self.timeline.selectedItems() else None
        record = self.current or {}
        event = next((item for item in record.get("events", []) if item["id"] == event_id), None)
        if not event:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Edit clinical entry")
        form = QFormLayout(dialog)
        text_input = QLineEdit(event["text"])
        time_input = QLineEdit(event.get("clinical_time") or "")
        time_input.setPlaceholderText("HH:MM (leave blank to keep existing)")
        form.addRow("Statement", text_input)
        form.addRow("Clinical time", time_input)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.worker.submit("manual_edit", (event["id"], text_input.text(), time_input.text()))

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
        self._refresh_manual_controls()

    def toggle_cad_feed(self) -> None:
        self.dispatch.running = not self.dispatch.running
        self.cad_toggle.setText("Pause CAD" if self.dispatch.running else "Resume CAD")

    def search_map_location(self) -> None:
        query = self.map_search.text().strip()
        if not query or not self.live_map_network:
            return
        self.dispatch_detail.setText(f"Searching map for “{query}”...")
        self.map_executor.submit(lambda: self._map_search_done.emit(nominatim_search(query)))

    def _on_map_search_result(self, result) -> None:
        if not result:
            self.show_problem("Could not locate that place (check spelling or network).")
            return
        lat, lon, display_name = result
        self.dispatch.recenter_sector(lat, lon)
        self.dispatch_map.set_view(lat, lon, 13)
        self.dispatch_detail.setText(f"Centered on {display_name[:70]} — loading nearby hospitals...")
        self.load_real_hospitals()
        self._fetch_active_routes()
        self.refresh_dispatch()

    def load_real_hospitals(self) -> None:
        if not self.live_map_network:
            return
        lat, lon = self.dispatch_map.view_lat, self.dispatch_map.view_lon
        self.map_executor.submit(lambda: self._hospitals_done.emit(overpass_nearby_hospitals(lat, lon)))

    def _on_hospitals_result(self, rows: list[dict]) -> None:
        if rows:
            self.dispatch.set_hospitals_from_osm(rows)
            self.selected_hospital_id = self.dispatch.hospitals[0].hospital_id
            self._fetch_active_routes()
            self.refresh_dispatch()

    def _fetch_active_routes(self) -> None:
        if not self.live_map_network:
            return
        for unit in self.dispatch.ambulances:
            call = self.dispatch.find_call(unit.assigned_call_id)
            hospital = self.dispatch.find_hospital(unit.target_hospital_id)
            if call and unit.status == "En Route":
                self._request_route(unit.unit_id, "to_call", unit.lat, unit.lon, call.lat, call.lon)
            if call and hospital:
                self._request_route(unit.unit_id, "to_hospital", call.lat, call.lon, hospital.lat, hospital.lon)

    def _request_route(self, unit_id: str, leg: str, lat1: float, lon1: float, lat2: float, lon2: float) -> None:
        if not self.live_map_network:
            return
        self.map_executor.submit(
            lambda: self._route_done.emit(unit_id, leg, osrm_driving_route(lat1, lon1, lat2, lon2))
        )

    def _on_route_result(self, unit_id: str, leg: str, payload) -> None:
        if payload:
            points, dist_km, eta_min = payload
            self.dispatch.set_unit_route(unit_id, leg, points, dist_km, eta_min)
            self.refresh_dispatch()

    def simulate_911_call(self) -> None:
        call = self.dispatch.add_incoming_call()
        self.selected_call_id = call.call_id
        self.dispatch_map.set_view(call.lat, call.lon)
        self.refresh_dispatch()

    def dispatch_selected_call(self) -> None:
        if not self.selected_call_id:
            return
        result = self.dispatch.dispatch_nearest(self.selected_call_id)
        if result:
            unit, hospital = result
            self.selected_unit_id = unit.unit_id
            self.selected_hospital_id = hospital.hospital_id
            if call := self.dispatch.find_call(self.selected_call_id):
                self._request_route(unit.unit_id, "to_call", unit.lat, unit.lon, call.lat, call.lon)
                self._request_route(unit.unit_id, "to_hospital", call.lat, call.lon, hospital.lat, hospital.lon)
        else:
            self.show_problem("No available ambulance unit or open call selected to dispatch.")
        self.refresh_dispatch()

    def route_to_selected_hospital(self) -> None:
        if self.selected_call_id and self.selected_hospital_id:
            if not self.dispatch.assign_hospital(self.selected_call_id, self.selected_hospital_id):
                self.show_problem("Selected hospital is on divert or no active call is selected.")
            else:
                self._fetch_active_routes()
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

    def create_demo_exchange_encounters(self) -> None:
        id1, id2 = create_jury_demo_encounters(self.exchange.store)
        self.update_records(self.exchange.store.records())
        idx = self.exch_encounter.findData(id1)
        if idx >= 0:
            self.exch_encounter.setCurrentIndex(idx)
        self.exch_portal_status.setText(
            f"Created 2 closed synthetic encounters ({id1[:8]}, {id2[:8]}). Queue one to FHIR hospital and one to PDF-only."
        )

    def toggle_relay_online(self, offline: bool) -> None:
        self.exchange.relay_online = not offline
        if not offline:
            self.retry_exchange_outbox()

    def queue_exchange_handover(self) -> None:
        enc_id = self.exch_encounter.currentData()
        hosp_id = self.exch_hospital.currentData()
        if not enc_id or not hosp_id:
            self.show_problem("Select or create an encounter before queueing a hospital handover.")
            return
        entry = self.exchange.queue_handover(enc_id, hosp_id)
        self.selected_package_id = entry["package_id"]
        self.refresh_exchange()

    def retry_exchange_outbox(self) -> None:
        self.exchange.retry_pending()
        self.refresh_exchange()

    def on_exchange_selected(self) -> None:
        item = self.exch_table.item(self.exch_table.currentRow(), 0)
        if item and self.exch_table.selectedItems():
            self.selected_package_id = item.data(Qt.ItemDataRole.UserRole)
            self._inspect_exchange_entry()

    def exchange_request_pull(self) -> None:
        if self.selected_package_id:
            self.exchange.request_hospital_pull(self.selected_package_id)
            self.refresh_exchange()

    def exchange_approve_consent(self) -> None:
        if self.selected_package_id:
            self.exchange.approve_simulated_consent(self.selected_package_id)
            self.refresh_exchange()

    def exchange_retrieve_and_ack(self) -> None:
        if not self.selected_package_id:
            return
        try:
            entry, imported = self.exchange.hospital_retrieve_and_ack(
                self.selected_package_id, self.exch_manual_ref.text().strip() or None
            )
            self.exch_manual_ref.clear()
            self.refresh_exchange()
            self.exch_receipt_view.setPlainText(
                json.dumps(
                    {
                        "hospital_import_or_filing": imported,
                        "receipt": {
                            "delivery_state": entry["delivery_state"],
                            "relay_receipt_id": entry["relay_receipt_id"],
                            "hospital_chart_ref": entry["hospital_chart_ref"],
                            "ack_mode": entry["ack_mode"],
                            "ack_note": entry["ack_note"],
                        },
                        "privacy_boundary": "Raw audio, raw transcripts, encounter.json, and local audit stayed on ambulance.",
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        except (PermissionError, ValueError, RuntimeError) as error:
            self.show_problem(str(error))

    def open_exchange_pdf(self) -> None:
        if not self.selected_package_id:
            return
        import base64

        entry = self.exchange.outbox.get_entry(self.selected_package_id)
        out = self.settings.data / "relay_downloads" / f"handover-{entry['package_id'][:8]}-v{entry['version']}.pdf"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(entry["package"]["handover_pdf_b64"]))
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(out)))

    def refresh_exchange(self) -> None:
        entries = self.exchange.outbox.list_entries()
        if entries and not any(e["package_id"] == self.selected_package_id for e in entries):
            self.selected_package_id = entries[0]["package_id"]
        state_labels = {
            "queued": "Queued",
            "retry_scheduled": "Retry scheduled",
            "uploaded_to_relay": "Uploaded to relay",
            "retrieved_by_hospital": "Retrieved by hospital",
            "acknowledged": "Acknowledged",
        }
        consent_labels = {"pending_request": "Pending", "requested": "Requested", "approved": "Approved"}
        self.exch_table.blockSignals(True)
        fill_table(
            self.exch_table,
            [
                (
                    e["package_id"][:8],
                    f"v{e['version']}",
                    e["patient_id"],
                    f"{e['hospital_name']} ({'FHIR' if e['hospital_readiness'] == 'fhir_ready' else 'PDF'})",
                    state_labels.get(e["delivery_state"], e["delivery_state"]),
                    consent_labels.get(e["consent_status"], e["consent_status"]),
                    e.get("relay_receipt_id") or "—",
                    e.get("hospital_chart_ref") or "—",
                )
                for e in entries
            ],
        )
        self._sync_table_selection(self.exch_table, [e["package_id"] for e in entries], self.selected_package_id)
        self._inspect_exchange_entry()

    def _inspect_exchange_entry(self) -> None:
        if not self.selected_package_id:
            for btn in (self.exch_req_btn, self.exch_consent_btn, self.exch_ack_btn, self.exch_pdf_btn):
                btn.setEnabled(False)
            return
        try:
            entry = self.exchange.outbox.get_entry(self.selected_package_id)
        except KeyError:
            return
        hosp = get_hospital(entry["hospital_id"])
        uploaded = entry["delivery_state"] in {"uploaded_to_relay", "retrieved_by_hospital", "acknowledged"}
        self.exch_req_btn.setEnabled(uploaded and entry["consent_status"] == "pending_request")
        self.exch_consent_btn.setEnabled(uploaded and entry["consent_status"] != "approved")
        self.exch_ack_btn.setEnabled(uploaded and entry["consent_status"] == "approved")
        self.exch_pdf_btn.setEnabled(True)
        self.exch_portal_status.setText(
            f"{hosp.name} ({hosp.badge})  •  State: {entry['delivery_state'].replace('_', ' ')}  •  "
            f"Consent: {entry['consent_status']}  •  Chart Ref: {entry.get('hospital_chart_ref') or 'Pending'}"
        )
        self.exch_fhir_view.setPlainText(json.dumps(entry["package"]["fhir_document"], indent=2, ensure_ascii=False))
        self.exch_receipt_view.setPlainText(
            json.dumps(
                {
                    "package_id": entry["package_id"],
                    "version": entry["version"],
                    "delivery_state": entry["delivery_state"],
                    "consent_status": entry["consent_status"],
                    "relay_receipt_id": entry["relay_receipt_id"],
                    "hospital_chart_ref": entry["hospital_chart_ref"],
                    "ack_mode": entry["ack_mode"],
                    "ack_note": entry["ack_note"],
                    "last_error": entry["last_error"],
                    "sha256": entry["package"]["sha256"],
                    "stays_on_ambulance": ["raw_audio", "raw_transcripts", "encounter.json", "local_audit_chain"],
                },
                indent=2,
                ensure_ascii=False,
            )
        )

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
        selected_enc = self.exch_encounter.currentData()
        self.exch_encounter.blockSignals(True)
        self.exch_encounter.clear()
        for record in self.record_list:
            self.exch_encounter.addItem(
                f"{record['patient']['id']}  •  {record['status'].capitalize()}  •  {local_clock(record['started_at'])}",
                record["id"],
            )
        idx = self.exch_encounter.findData(selected_enc)
        if idx >= 0:
            self.exch_encounter.setCurrentIndex(idx)
        self.exch_encounter.blockSignals(False)
        self.exch_send_btn.setEnabled(self.exch_encounter.count() > 0)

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

    @staticmethod
    def _populate_audio_combo(combo: QComboBox, default_label: str, devices: list[dict]) -> None:
        selected = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(default_label, None)
        for device in devices:
            tag = "  •  System default" if device.get("default") else ""
            combo.addItem(f"{device['name']}{tag}", device["index"])
        idx = combo.findData(selected)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

    def update_diagnostics(self, payload: dict) -> None:
        self.details.setPlainText(json.dumps(payload, indent=2, ensure_ascii=False))
        self._populate_audio_combo(self.inputs, "Default Windows input", payload.get("audio_inputs", []))
        self._populate_audio_combo(self.outputs, "Default Windows output", payload.get("audio_outputs", []))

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
        self.dispatch_map.shutdown()
        self.map_executor.shutdown(wait=False, cancel_futures=True)
        self.worker.stop.set()
        if self.worker.isRunning():
            self.setEnabled(False)
            self.pipeline_state.setText("Finishing local work")
            event.ignore()
            QTimer.singleShot(250, self.close)
        else:
            event.accept()
