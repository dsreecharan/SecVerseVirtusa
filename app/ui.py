from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QSettings, QThreadPool, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QScrollArea, QSplitter, QStackedWidget, QTabBar, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from app.dispatch import DispatchCenter
from app.encounters import PENDING, describe, utterance_capture_times
from app.handover_transfer import FACILITIES, LOCAL_RELAY_CREDENTIALS, transfer_configuration
from app.map_services import nominatim_search, osrm_driving_route, overpass_nearby_hospitals
from app.map_widget import LiveMapWidget
from app.reporting import clinical_clock, report_status, timeline_order
from app.settings import Settings
from app.storage import Store
from app.transfer_relay import RelayServer, RelayStore
from app.transfer_ui import TransferPanel
from app.ui_components import THEMES, EventList, VoiceWave, card, icon, label, stylesheet
from app.ui_edit import EntryEditor
from app.ui_report import DocumentJob, paint_print_job, preview_page, print_pdf
from app.worker import Worker

PAGE_ITEMS = (
    ("Overview", "layout-dashboard"),
    ("Clinical timeline", "clipboard-list"),
    ("Voice assistant", "audio-lines"),
    ("Vitals", "heart-pulse"),
    ("Operator dispatch", "activity"),
    ("Encounter history", "history"),
    ("Handover", "file-text"),
    ("Hospital exchange", "monitor"),
    ("Diagnostics", "stethoscope"),
    ("Settings", "settings"),
)
PAGES = tuple(name for name, _ in PAGE_ITEMS)
TIMELINE_PAGE = 1
VITALS_PAGE = 3
DISPATCH_PAGE = 4
HANDOVER_PAGE = 6
HOSPITAL_EXCHANGE_PAGE = 7
DIAGNOSTICS_PAGE = 8
VITALS = ("Heart rate", "SpO2", "Blood pressure", "Respiratory rate")
VITAL_LABELS = {"spo2": "SpO2"}
EVENT_ICONS = {"finding": "stethoscope", "observation": "clipboard-list", "medication": "pill",
               "procedure": "activity", "vital": "heart-pulse"}


def local_clock(value: str | None) -> str:
    if value and "T" in value:
        return datetime.fromisoformat(value).astimezone().strftime("%d %b %H:%M:%S")
    return value or "Unknown"


def table(headers: tuple[str, ...], stretch: int = -1) -> QTableWidget:
    widget = QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.setShowGrid(False)
    widget.setAlternatingRowColors(True)
    widget.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(32)
    header = widget.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(stretch % len(headers), QHeaderView.ResizeMode.Stretch)
    return widget


def fill_table(widget: QTableWidget, rows: list[tuple]) -> None:
    if getattr(widget, "rendered_rows", None) == rows:
        return
    widget.rendered_rows = rows
    widget.setUpdatesEnabled(False)
    widget.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            widget.setItem(i, j, item)
    widget.setUpdatesEnabled(True)


def readout(text: str = "") -> QPlainTextEdit:
    editor = QPlainTextEdit(text)
    editor.setReadOnly(True)
    return editor


def row_layout(*widgets) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(8)
    for widget in widgets:
        layout.addWidget(widget)
    return layout


class MonitorTrace(QWidget):
    def __init__(self):
        super().__init__()
        self.samples = []
        self.theme = THEMES["Dark"]
        self.setMinimumHeight(155)
        self.setAccessibleName("Simulated measurement history chart")

    def set_samples(self, samples: list) -> None:
        recent = samples[-24:]
        if recent != self.samples:
            self.samples = recent
            self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        values = [float(sample["fields"]["value"]) for sample in self.samples if sample["fields"]["value"] is not None]
        painter.setPen(QColor(self.theme["muted"]))
        if not values:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Waiting for simulated samples")
            return
        low, high = min(values), max(values)
        span = max(high - low, 1.0)
        area = self.rect().adjusted(44, 15, -18, -22)
        painter.setPen(QPen(QColor(self.theme["border"]), 1))
        painter.drawLine(area.bottomLeft(), area.bottomRight())
        painter.setPen(QColor(self.theme["muted"]))
        painter.drawText(4, area.top() + 12, f"{high:.0f}")
        painter.drawText(4, area.bottom(), f"{low:.0f}")
        points = []
        for index, sample in enumerate(self.samples):
            value = sample["fields"]["value"]
            if value is None:
                continue
            x = area.left() + (area.width() * index / max(1, len(self.samples) - 1))
            y = area.bottom() - ((float(value) - low) / span) * max(1, area.height())
            points.append(QPointF(x, y))
        painter.setPen(QPen(QColor(self.theme["accent"]), 2.1))
        painter.setBrush(QColor(self.theme["accent"]))
        prior = None
        for point in points:
            if prior is not None:
                painter.drawLine(prior, point)
            painter.drawEllipse(point, 2.8, 2.8)
            prior = point


class Window(QMainWindow):
    _map_search_done = Signal(object)
    _hospitals_done = Signal(list)
    _route_done = Signal(str, str, object)

    def __init__(self, settings: Settings, listen: bool = True, demonstration: bool = False,
                 start_worker: bool = True):
        super().__init__()
        self.settings = settings
        self.live_map_network = start_worker
        self.map_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="map-api")
        self.preferences = QSettings(str(settings.data / "appearance.ini"), QSettings.Format.IniFormat)
        self.theme_name = self.preferences.value("theme", "Dark")
        if self.theme_name not in THEMES:
            self.theme_name = "Dark"
        self.reduced_motion = self.preferences.value("reduced_motion", False, type=bool)
        self.theme = THEMES[self.theme_name]
        self.current = None
        self.preview_samples = None
        self.timeline_override = None
        self.history_record = None
        self.entry_editor = None
        self.record_list = []
        self.latest_path = None
        self.report_encounter_id = None
        self.transfer_panel = None
        self._embedded_relay = None
        self._embedded_relay_thread = None
        self._last_auto_transferred_key = None
        self._dispatch_routed = False
        self._reviewed_closed_cache: dict[str, bool] = {}
        self.history_path = None
        self.report_pages = 0
        self.report_index = 0
        self.preview_request = None
        self.preview_image = None
        self.voice_state = "Initializing"
        self.clarification = False
        self.models_ready = False
        self.level_widgets = []
        self.voice_panels = []
        self.icon_widgets = []
        self.event_lists = []
        self.vitals = {}
        self.effect = None
        self.animation = None
        self.nav_motion = None
        self.metric_animations = {}
        self.dispatch = DispatchCenter.demo()
        self.selected_call_id = self.dispatch.calls[1].call_id
        self.selected_unit_id = self.dispatch.ambulances[0].unit_id
        self.selected_hospital_id = self.dispatch.hospitals[0].hospital_id
        self.wake_timer = QTimer(self)
        self.wake_timer.setSingleShot(True)
        self.wake_timer.timeout.connect(self.refresh_voice)
        self.documents = QThreadPool(self)
        self.documents.setMaxThreadCount(1)
        self.documents.setExpiryTimeout(4000)
        self.worker = Worker(settings, listen, demonstration)
        self.setWindowTitle("SecVerse Edge — Clinical Command Center")
        self.resize(1300, 830)
        self.setMinimumSize(980, 680)
        self._map_search_done.connect(self._on_map_search_result)
        self._hospitals_done.connect(self._on_hospitals_result)
        self._route_done.connect(self._on_route_result)
        self.build(listen, demonstration, start_worker)
        self.connect_worker()
        self.apply_appearance()
        self.update_snapshot(None)
        self.refresh_dispatch()
        self.set_voice_state(self.voice_state)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        if start_worker:
            self.worker.start()
            self._fetch_active_routes()
            self.load_real_hospitals()

    def make_button(self, text: str, symbol: str, callback=None, *, primary: bool = False) -> QPushButton:
        button = QPushButton(text)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if primary:
            button.setObjectName("Primary")
        if callback is not None:
            button.clicked.connect(callback)
        self.icon_widgets.append((button, symbol))
        return button

    def build(self, listen: bool, demonstration: bool, start_worker: bool = True) -> None:
        central = QWidget()
        central.setObjectName("Workspace")
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(210)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(13, 18, 13, 14)
        side.setSpacing(4)
        identity = QHBoxLayout()
        mark = QLabel()
        mark.setFixedSize(29, 28)
        self.icon_widgets.append((mark, "audio-lines"))
        identity.addWidget(mark)
        identity.addWidget(label("SecVerse Edge", "Brand"), 1)
        side.addLayout(identity)
        side.addSpacing(18)
        self.navigation = QButtonGroup(self)
        self.navigation.setExclusive(True)
        for index, (name, symbol) in enumerate(PAGE_ITEMS):
            if index in (0, DIAGNOSTICS_PAGE):
                if index:
                    side.addSpacing(14)
                group = label("Clinical & dispatch" if index == 0 else "System", "NavGroup")
                group.setContentsMargins(10, 1, 0, 3)
                side.addWidget(group)
            choice = self.make_button(name, symbol)
            choice.setObjectName("Navigation")
            choice.setCheckable(True)
            self.navigation.addButton(choice, index)
            side.addWidget(choice)
        side.addStretch()
        context, context_layout = card("Notice")
        context_layout.setContentsMargins(10, 9, 10, 9)
        context_layout.addWidget(label("Synthetic training", "Badge"))
        context_layout.addWidget(label(f"Wake phrase  ·  {self.settings.wake_phrase}", "Caption"))
        side.addWidget(context)
        self.nav_marker = QFrame(sidebar)
        self.nav_marker.setFixedSize(3, 19)
        self.nav_marker.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.nav_marker.hide()
        root.addWidget(sidebar)

        workspace = QVBoxLayout()
        workspace.setContentsMargins(23, 13, 23, 13)
        workspace.setSpacing(10)
        top = QFrame()
        top.setObjectName("TopBar")
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(0, 0, 0, 10)
        self.heading = label(PAGES[0], "Heading")
        self.offline = label("Loading local models", "Status")
        top_row.addWidget(self.heading, 1)
        top_row.addWidget(self.offline)
        workspace.addWidget(top)
        self.notice, notice_layout = card("Notice")
        notice_layout.setContentsMargins(10, 4, 6, 4)
        notice_row = QHBoxLayout()
        self.warning = label("", "Warning")
        warning_icon = QLabel()
        self.icon_widgets.append((warning_icon, "triangle-alert"))
        notice_row.addWidget(warning_icon)
        notice_row.addWidget(self.warning, 1)
        dismiss = self.make_button("", "x", lambda: self.notice.hide())
        dismiss.setAccessibleName("Dismiss notification")
        dismiss.setFixedWidth(34)
        notice_row.addWidget(dismiss)
        notice_layout.addLayout(notice_row)
        self.notice.hide()
        workspace.addWidget(self.notice)
        self.stack = QStackedWidget()
        workspace.addWidget(self.stack, 1)
        root.addLayout(workspace, 1)
        self.build_overview()
        self.build_timeline()
        self.build_voice(demonstration)
        self.build_monitor()
        self.build_dispatch()
        self.build_records()
        self.build_reports()
        self.build_hospital_exchange(start_worker)
        self.build_diagnostics()
        self.build_settings(listen)
        self.navigation.idClicked.connect(self.navigate)
        self.navigation.button(0).setChecked(True)
        QTimer.singleShot(0, lambda: self.move_nav_marker(self.stack.currentIndex(), animate=False))

    def page(self, *, scroll: bool = False) -> QVBoxLayout:
        body = QWidget()
        body.setObjectName("Workspace")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 3, 0, 1)
        layout.setSpacing(12)
        if scroll:
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            area.setWidget(body)
            self.stack.addWidget(area)
        else:
            self.stack.addWidget(body)
        return layout

    def navigate(self, index: int) -> None:
        self.navigation.button(index).setChecked(True)
        if self.stack.currentIndex() == index:
            return
        self.finish_transition()
        self.stack.setCurrentIndex(index)
        self.heading.setText(PAGES[index])
        self.move_nav_marker(index, animate=True)
        if index == HANDOVER_PAGE and self.latest_path and self.preview_image is None:
            self.request_preview()
        if index == HOSPITAL_EXCHANGE_PAGE and self.transfer_panel:
            self.transfer_panel.start()
        if self.reduced_motion or not self.isVisible():
            return
        page = self.stack.currentWidget()
        self.effect = QGraphicsOpacityEffect(page)
        page.setGraphicsEffect(self.effect)
        self.animation = QPropertyAnimation(self.effect, b"opacity", self)
        self.animation.setStartValue(.78)
        self.animation.setEndValue(1.0)
        self.animation.setDuration(155)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.finished.connect(self.finish_transition)
        self.animation.start()

    def move_nav_marker(self, index: int, *, animate: bool) -> None:
        item = self.navigation.button(index)
        target = QPoint(5, item.y() + (item.height() - self.nav_marker.height()) // 2)
        if self.nav_motion is not None:
            self.nav_motion.stop()
            self.nav_motion.deleteLater()
            self.nav_motion = None
        if self.reduced_motion or not animate or not self.nav_marker.isVisible():
            self.nav_marker.move(target)
        else:
            self.nav_motion = QPropertyAnimation(self.nav_marker, b"pos", self)
            self.nav_motion.setDuration(160)
            self.nav_motion.setEasingCurve(QEasingCurve.Type.OutCubic)
            self.nav_motion.setStartValue(self.nav_marker.pos())
            self.nav_motion.setEndValue(target)
            self.nav_motion.start()
        self.nav_marker.show()
        self.nav_marker.raise_()

    def finish_transition(self) -> None:
        if self.animation is not None:
            self.animation.stop()
            self.animation.deleteLater()
            self.animation = None
        if self.effect is not None:
            self.stack.currentWidget().setGraphicsEffect(None)
            self.effect = None

    def apply_appearance(self) -> None:
        self.theme_name = self.theme_selector.currentText()
        self.reduced_motion = self.motion.isChecked()
        self.theme = THEMES[self.theme_name]
        self.preferences.setValue("theme", self.theme_name)
        self.preferences.setValue("reduced_motion", self.reduced_motion)
        if self.reduced_motion:
            self.finish_transition()
            self.move_nav_marker(self.stack.currentIndex(), animate=False)
        self.setStyleSheet(stylesheet(self.theme))
        self.nav_marker.setStyleSheet(f"background: {self.theme['accent']}; border-radius: 1px;")
        for widget, symbol in self.icon_widgets:
            color = self.theme["on_action" if widget.objectName() == "Primary" else "accent"]
            if isinstance(widget, QLabel):
                widget.setPixmap(icon(symbol, color, 21).pixmap(21, 21))
            else:
                widget.setIcon(icon(symbol, color, 17))
                widget.setIconSize(icon(symbol, color, 17).actualSize(widget.iconSize()))
        for events in self.event_lists:
            events.set_theme(self.theme)
        for wave in self.level_widgets:
            wave.configure(self.theme, self.reduced_motion)
        self.trace.theme = self.theme
        self.trace.update()
        self.refresh_voice()

    def event_list(self, *, compact=False) -> EventList:
        widget = EventList(compact=compact)
        self.event_lists.append(widget)
        return widget

    def voice_panel(self, *, compact: bool = False) -> QFrame:
        frame, layout = card("VoiceCard")
        row = QHBoxLayout()
        text = QVBoxLayout()
        text.setSpacing(4)
        title = label("Voice assistant", "Section")
        state = label("Starting", "VoiceTitle")
        detail = label("", "Caption")
        text.addWidget(title)
        text.addWidget(state)
        text.addWidget(detail)
        row.addLayout(text, 5)
        wave = VoiceWave()
        row.addWidget(wave, 6 if compact else 11)
        self.level_widgets.append(wave)
        layout.addLayout(row)
        listen = self.make_button("Listen now", "mic", lambda: self.worker.submit("listen"), primary=True)
        stop = self.make_button("Stop reply", "square", self.worker.interrupt_playback)
        actions = row_layout(listen, stop)
        actions.addStretch()
        layout.addLayout(actions)
        self.voice_panels.append((state, detail, listen, stop))
        return frame

    def build_overview(self) -> None:
        layout = self.page(scroll=True)
        work = QHBoxLayout()
        work.setSpacing(12)
        work.addWidget(self.voice_panel(compact=True), 6)
        encounter, details = card()
        details.addWidget(label("Current encounter", "Section"))
        self.patient_name = label("No open encounter", "Metric")
        self.encounter_meta = label("Say the wake phrase or use controls below", "Caption")
        self.encounter_clock = label("", "Caption")
        details.addWidget(self.patient_name)
        details.addWidget(self.encounter_meta)
        details.addWidget(self.encounter_clock)
        self.start_encounter_btn = self.make_button("Start new encounter", "activity",
                                                    lambda: self.submit_manual("start a new encounter"), primary=True)
        self.pause_encounter_btn = self.make_button("Pause", "square", self.toggle_pause_encounter)
        self.summary_btn = self.make_button("Patient summary", "clipboard-list",
                                            lambda: self.submit_manual("patient summary"))
        self.close_encounter_btn = self.make_button("Close encounter", "file-text", self.handle_close_button)
        self.cancel_close_btn = self.make_button("Cancel close", "x", lambda: self.submit_manual("cancel close"))
        self.cancel_close_btn.hide()
        btn_row_1 = row_layout(self.start_encounter_btn, self.pause_encounter_btn, self.summary_btn)
        btn_row_2 = row_layout(self.close_encounter_btn, self.cancel_close_btn)
        btn_row_2.addStretch()
        details.addStretch()
        details.addLayout(btn_row_1)
        details.addLayout(btn_row_2)
        work.addWidget(encounter, 4)
        layout.addLayout(work)

        vital_title = QHBoxLayout()
        vital_title.addWidget(label("Latest vitals", "Section"), 1)
        vital_title.addWidget(self.make_button("View monitor", "heart-pulse", lambda: self.navigate(VITALS_PAGE)))
        layout.addLayout(vital_title)
        metrics = QHBoxLayout()
        metrics.setSpacing(9)
        for metric in VITALS:
            frame, inner = card()
            inner.setContentsMargins(12, 10, 12, 10)
            value = label("—", "Metric")
            provenance = label("Awaiting reading", "Caption")
            inner.addWidget(label(metric, "Caption"))
            inner.addWidget(value)
            inner.addWidget(provenance)
            self.vitals[metric] = (value, provenance, None)
            metrics.addWidget(frame, 1)
        layout.addLayout(metrics)

        columns = QHBoxLayout()
        columns.setSpacing(12)
        recent, recent_layout = card()
        recent_header = QHBoxLayout()
        recent_header.addWidget(label("Recent documentation", "Section"), 1)
        recent_header.addWidget(self.make_button("Timeline", "chevron-right", lambda: self.navigate(TIMELINE_PAGE)))
        recent_layout.addLayout(recent_header)
        self.recent = self.event_list(compact=True)
        self.recent.setMinimumHeight(164)
        self.recent.itemActivated.connect(self.open_event)
        self.empty_recent = label("Narrated clinical entries will appear here.", "Caption")
        recent_layout.addWidget(self.empty_recent)
        recent_layout.addWidget(self.recent, 1)
        columns.addWidget(recent, 6)
        confirm, confirmation_layout = card()
        self.confirmation_title = label("Awaiting confirmation", "Section")
        self.confirmation_hint = label("Pending entries will appear here.", "Caption")
        self.pending = self.event_list(compact=True)
        self.pending.setMinimumHeight(113)
        self.pending.itemActivated.connect(self.open_event)
        confirmation_layout.addWidget(self.confirmation_title)
        confirmation_layout.addWidget(self.confirmation_hint)
        confirmation_layout.addWidget(self.pending, 1)
        columns.addWidget(confirm, 4)
        layout.addLayout(columns, 1)

    def build_timeline(self) -> None:
        layout = self.page()
        self.timeline_status = label("Waiting for an encounter", "Caption")
        toolbar = QHBoxLayout()
        toolbar.addWidget(self.timeline_status, 1)
        self.timeline_read_btn = self.make_button("Read back", "audio-lines",
                                                  lambda: self.review_selected("read", True))
        self.timeline_confirm_btn = self.make_button("Confirm", "activity",
                                                     lambda: self.review_selected("confirm", False), primary=True)
        self.timeline_confirm_all_btn = self.make_button("Confirm all", "clipboard-list",
                                                         lambda: self.review_selected("confirm_all", False))
        self.timeline_reject_btn = self.make_button("Reject", "x", lambda: self.review_selected("reject", False))
        self.timeline_defer_btn = self.make_button("Skip", "chevron-right",
                                                   lambda: self.review_selected("defer", False))
        self.current_timeline_button = self.make_button("Current encounter", "chevron-left",
                                                        self.show_current_timeline)
        self.current_timeline_button.hide()
        for button in (self.timeline_read_btn, self.timeline_confirm_btn, self.timeline_confirm_all_btn,
                       self.timeline_reject_btn, self.timeline_defer_btn, self.current_timeline_button):
            toolbar.addWidget(button)
        layout.addLayout(toolbar)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        catalogue, listing = card()
        catalogue.setMinimumWidth(365)
        listing.addWidget(label("Clinical entries", "Section"))
        self.timeline = self.event_list()
        self.timeline.itemSelectionChanged.connect(self.inspect_event)
        self.timeline.itemDoubleClicked.connect(lambda *_: self.edit_current_entry())
        self.empty_timeline = label("Start an encounter to document a clinical entry.", "Caption")
        listing.addWidget(self.empty_timeline)
        listing.addWidget(self.timeline, 1)
        split.addWidget(catalogue)
        evidence, evidence_layout = card()
        evidence.setMinimumWidth(245)
        evidence_layout.addWidget(label("Entry evidence", "Section"))
        self.evidence_status = label("Select an entry to review its source.", "Caption")
        evidence_layout.addWidget(self.evidence_status)
        self.evidence_panel = readout()
        self.evidence_panel.setPlaceholderText("Transcript and correction details")
        evidence_layout.addWidget(self.evidence_panel, 1)
        self.edit_button = self.make_button("Edit entry", "clipboard-list", self.edit_current_entry, primary=True)
        self.timeline_edit_btn = self.edit_button
        self.delete_button = self.make_button("Delete entry", "x", self.delete_current_entry)
        evidence_layout.addLayout(row_layout(self.edit_button, self.delete_button))
        self.raw_button = self.make_button("Show raw evidence", "clipboard-list")
        self.raw_button.setCheckable(True)
        self.raw_button.toggled.connect(self.inspect_event)
        evidence_layout.addWidget(self.raw_button)
        split.addWidget(evidence)
        split.setSizes([560, 355])
        layout.addWidget(split, 1)

    def build_voice(self, demonstration: bool) -> None:
        layout = self.page()
        layout.addWidget(self.voice_panel())
        manual_row = QHBoxLayout()
        manual_row.setSpacing(8)
        self.manual_input = QLineEdit()
        self.manual_input.setPlaceholderText(
            "Type any command or clinical statement and press Enter (e.g., 'Please open a fresh patient chart.')"
        )
        self.manual_input.returnPressed.connect(self.send_manual_input)
        self.manual_send_btn = self.make_button("Send command", "audio-lines", self.send_manual_input, primary=True)
        manual_row.addWidget(self.manual_input, 1)
        manual_row.addWidget(self.manual_send_btn)
        layout.addLayout(manual_row)
        if demonstration:
            self.sample = QLineEdit()
            self.sample.setPlaceholderText("Type synthetic Piper audio text and press Enter")
            self.sample.returnPressed.connect(self.submit_sample)
            layout.addWidget(self.sample)
        split = QSplitter()
        split.setChildrenCollapsible(False)
        transcript, transcript_layout = card()
        transcript_layout.addWidget(label("Live transcription", "Section"))
        self.voice_log = readout()
        self.voice_log.setPlaceholderText("Captured speech and typed commands will appear here.")
        self.voice_log.setMaximumBlockCount(160)
        transcript_layout.addWidget(self.voice_log, 1)
        split.addWidget(transcript)
        assistant, assistant_layout = card()
        assistant_layout.addWidget(label("Assistant reply", "Section"))
        self.assistant_reply = readout()
        self.assistant_reply.setPlaceholderText("Waiting for your first request.")
        assistant_layout.addWidget(self.assistant_reply, 1)
        assistant_layout.addWidget(label("Extracted evidence", "Section"))
        self.voice_entities = table(("Type", "Label", "Source text"), 2)
        assistant_layout.addWidget(self.voice_entities, 1)
        split.addWidget(assistant)
        split.setSizes([580, 365])
        layout.addWidget(split, 1)

    def build_monitor(self) -> None:
        layout = self.page()
        tabs = QTabBar()
        tabs.addTab("Simulated monitor")
        tabs.addTab("Documented vitals")
        layout.addWidget(tabs)
        self.vital_pages = QStackedWidget()
        tabs.currentChanged.connect(self.vital_pages.setCurrentIndex)
        layout.addWidget(self.vital_pages, 1)
        simulated = QWidget()
        simulator_layout = QVBoxLayout(simulated)
        simulator_layout.setContentsMargins(0, 0, 0, 0)
        simulator_layout.setSpacing(12)
        self.vital_pages.addWidget(simulated)
        frame, interior = card()
        actions = QHBoxLayout()
        self.monitor_status = label("Simulated monitor disconnected", "Caption")
        actions.addWidget(self.monitor_status, 1)
        self.connect_button = self.make_button("Connect simulator", "monitor", self.toggle_simulator, primary=True)
        self.connect_button.setEnabled(False)
        actions.addWidget(self.connect_button)
        interior.addLayout(actions)
        self.device_table = table(("Measurement", "Value", "Measured", "Signal", "Source"), 0)
        self.device_table.setMinimumHeight(108)
        interior.addWidget(self.device_table, 1)
        simulator_layout.addWidget(frame, 1)
        chart, chart_layout = card()
        toolbar = QHBoxLayout()
        toolbar.addWidget(label("Simulated trend", "Section"), 1)
        self.graph_metric = QComboBox()
        self.graph_metric.addItems(["Heart rate", "SpO2", "Respiratory rate", "Temperature", "Blood glucose"])
        self.graph_metric.currentTextChanged.connect(self.update_trace)
        toolbar.addWidget(self.graph_metric)
        chart_layout.addLayout(toolbar)
        self.trace = MonitorTrace()
        chart_layout.addWidget(self.trace)
        simulator_layout.addWidget(chart)
        self.device_history = table(("Measured", "Measurement", "Value", "Source"), 1)
        self.device_history.setAccessibleName("Simulated measurement history")
        simulator_layout.addWidget(self.device_history, 1)
        recorded, recorded_layout = card()
        recorded_layout.addWidget(label("Documented vital measurements", "Section"))
        self.documented_vitals = table(("Clinical time", "Measurement", "Value", "Verification"), 1)
        recorded_layout.addWidget(self.documented_vitals, 1)
        self.vital_pages.addWidget(recorded)

    def build_dispatch(self) -> None:
        layout = self.page()
        kpis = QHBoxLayout()
        kpis.setSpacing(10)
        for name, title, value in (
            ("cad_calls", "Live 112 calls", "0"),
            ("cad_available", "Units available", "0"),
            ("cad_active", "Units active", "0"),
            ("cad_hospitals", "Open hospitals", "0"),
        ):
            kpi_card, inner = card()
            inner.setContentsMargins(12, 9, 12, 9)
            inner.setSpacing(3)
            inner.addWidget(label(title, "Caption"))
            metric = label(value, "Metric")
            setattr(self, name + "_metric", metric)
            inner.addWidget(metric)
            kpis.addWidget(kpi_card, 1)
        layout.addLayout(kpis)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.map_search = QLineEdit()
        self.map_search.setPlaceholderText("Search city, area, or hospital (e.g., Madhapur, Bengaluru, Austin)")
        self.map_search.returnPressed.connect(self.search_map_location)
        toolbar.addWidget(self.map_search, 1)
        self.map_search_btn = self.make_button("Search", "activity", self.search_map_location)
        self.cad_hospitals_btn = self.make_button("Refresh hospitals", "heart-pulse", self.load_real_hospitals)
        self.cad_toggle = self.make_button("Pause CAD", "square", self.toggle_cad_feed)
        self.cad_new_call = self.make_button("+ 112 Call", "triangle-alert", self.simulate_112_call)
        for button in (self.map_search_btn, self.cad_hospitals_btn, self.cad_toggle, self.cad_new_call):
            toolbar.addWidget(button)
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
        left_split.setSizes([380, 200])
        main_split.addWidget(left_split)

        right_pane = QWidget()
        right_col = QVBoxLayout(right_pane)
        right_col.setContentsMargins(6, 0, 0, 0)
        right_col.setSpacing(10)

        incident_card, inc_layout = card()
        inc_layout.setContentsMargins(14, 12, 14, 12)
        inc_layout.setSpacing(9)
        inc_layout.addWidget(label("Selected incident & routing", "Caption"))
        self.dispatch_detail = label("Select a 112 call, ambulance, or hospital.", "Badge")
        self.dispatch_detail.setWordWrap(True)
        inc_layout.addWidget(self.dispatch_detail)
        self.cad_dispatch_btn = self.make_button("Dispatch nearest", "activity", self.dispatch_selected_call, primary=True)
        self.cad_route_btn = self.make_button("Route hospital", "heart-pulse", self.route_to_selected_hospital)
        self.cad_clear_btn = self.make_button("Clear", "x", self.clear_selected_call)
        inc_layout.addLayout(row_layout(self.cad_dispatch_btn, self.cad_route_btn, self.cad_clear_btn))
        self.dispatch_handover_status = label("Hospital handover: closes & auto-transfers to routed hospital", "Caption")
        self.dispatch_handover_status.setWordWrap(True)
        inc_layout.addWidget(self.dispatch_handover_status)
        handover_row = QHBoxLayout()
        self.cad_handover_btn = self.make_button("Send handover to hospital", "file-text", self.send_dispatch_handover, primary=True)
        self.auto_transfer_check = QCheckBox("Auto-send on close")
        self.auto_transfer_check.setChecked(True)
        handover_row.addWidget(self.cad_handover_btn)
        handover_row.addWidget(self.auto_transfer_check, 1)
        inc_layout.addLayout(handover_row)
        right_col.addWidget(incident_card)

        right_col.addWidget(label("Live 112 calls", "Section"))
        self.calls_table = table(("Call", "Priority", "Incident & Location", "Status", "Unit"), 2)
        self.calls_table.itemSelectionChanged.connect(self.on_call_selected)
        right_col.addWidget(self.calls_table, 1)
        main_split.addWidget(right_pane)

        main_split.setStretchFactor(0, 3)
        main_split.setStretchFactor(1, 2)
        main_split.setSizes([610, 380])
        layout.addWidget(main_split, 1)

    def build_records(self) -> None:
        layout = self.page()
        split = QSplitter()
        split.setChildrenCollapsible(False)
        records, listing = card()
        records.setMinimumWidth(260)
        listing.addWidget(label("Saved encounters", "Section"))
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Search patient, encounter or status")
        self.filter.textChanged.connect(self.update_records)
        listing.addWidget(self.filter)
        self.saved = QListWidget()
        self.saved.currentItemChanged.connect(self.select_history)
        listing.addWidget(self.saved, 1)
        split.addWidget(records)
        audit, details = card()
        details.addWidget(label("Audit trail", "Section"))
        self.history_status = label("Select an encounter to view its audit history.", "Caption")
        details.addWidget(self.history_status)
        self.history_table = table(("Timestamp", "Audit action"), 1)
        details.addWidget(self.history_table, 1)
        self.history_button = self.make_button("Open saved handover", "file-text", self.open_history)
        self.history_button.setEnabled(False)
        self.history_entries_button = self.make_button("Open clinical entries", "clipboard-list", self.open_history_entries)
        self.history_entries_button.setEnabled(False)
        details.addWidget(self.history_entries_button)
        details.addWidget(self.history_button)
        split.addWidget(audit)
        split.setSizes([340, 620])
        layout.addWidget(split, 1)

    def build_reports(self) -> None:
        layout = self.page()
        bar, bar_layout = card()
        self.report_status = label("Generate a handover for a current or saved encounter.", "Caption")
        bar_layout.addWidget(self.report_status)
        self.export_button = self.make_button("Generate handover", "file-text", self.export_current, primary=True)
        self.transfer_button = self.make_button("Transfer handover", "monitor", self.open_transfer)
        self.reports_open = self.make_button("Open export folder", "folder-open", self.open_export)
        self.reports_print = self.make_button("Print handover", "printer", self.print_current)
        self.report_data = self.make_button("Structured data", "book-open")
        formats = QMenu(self.report_data)
        formats.addAction("Open encounter JSON", lambda: self.open_data("encounter.json"))
        formats.addAction("Open FHIR-lite JSON", lambda: self.open_data("fhir-lite.json"))
        self.report_data.setMenu(formats)
        controls = row_layout(self.export_button, self.transfer_button, self.reports_open, self.report_data,
                              self.reports_print)
        controls.addStretch()
        bar_layout.addLayout(controls)
        for button in (self.reports_open, self.reports_print, self.report_data):
            button.setEnabled(False)
        layout.addWidget(bar)
        documents = QHBoxLayout()
        self.report_tabs = QTabBar()
        self.report_tabs.addTab("Handover")
        self.report_tabs.addTab("Supplement")
        self.report_tabs.setTabEnabled(1, False)
        self.report_tabs.currentChanged.connect(self.report_tab_changed)
        documents.addWidget(self.report_tabs)
        documents.addStretch()
        self.zoom = QComboBox()
        self.zoom.addItems(["Fit page", "Fit width"])
        self.zoom.setAccessibleName("PDF zoom")
        self.zoom.currentIndexChanged.connect(self.display_preview)
        documents.addWidget(self.zoom)
        self.prev_page = self.make_button("", "chevron-left", lambda: self.change_report_page(-1))
        self.next_page = self.make_button("", "chevron-right", lambda: self.change_report_page(1))
        self.prev_page.setAccessibleName("Previous PDF page")
        self.next_page.setAccessibleName("Next PDF page")
        self.page_count = label("", "Caption")
        for item in (self.prev_page, self.page_count, self.next_page):
            documents.addWidget(item)
        layout.addLayout(documents)
        self.preview_scroll = QScrollArea()
        self.preview_scroll.setObjectName("Paper")
        self.preview_scroll.setWidgetResizable(True)
        stage = QWidget()
        stage.setObjectName("PaperStage")
        stage_layout = QVBoxLayout(stage)
        stage_layout.setContentsMargins(0, 0, 0, 0)
        self.preview = QLabel("Your handover preview will appear here.")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.preview.setMargin(17)
        stage_layout.addWidget(self.preview, 1)
        self.preview_scroll.setWidget(stage)
        layout.addWidget(self.preview_scroll, 1)
        self.update_report_paging()

    def _start_embedded_relay(self) -> tuple[str, str] | None:
        try:
            from scripts.handover_demo import CREDENTIALS_FILE, credentials

            root = (self.settings.data / "handover-relay").resolve()
            root.mkdir(parents=True, exist_ok=True)
            auth = credentials(root)
            store = RelayStore(root / "relay.sqlite3", bytes.fromhex(auth["key"]))
            server = RelayServer(0, store, auth["sender"], auth["hospitals"])
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}"
            os.environ["SECVERSE_RELAY_URL"] = url
            os.environ["SECVERSE_RELAY_TOKEN"] = auth["sender"]
            os.environ[LOCAL_RELAY_CREDENTIALS] = str(root / CREDENTIALS_FILE)
            self._embedded_relay = server
            self._embedded_relay_thread = thread
            return url, auth["sender"]
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            return None

    def _seed_demo_handover_encounters(self) -> None:
        store = self.worker.service.store if hasattr(self.worker, "service") else Store(self.settings.data)
        if not [r for r in store.records() if r.get("status") == "closed"]:
            from scripts.handover_demo import seed_encounter

            seed_encounter(store)
            self.update_records(store.records())
        if self.transfer_panel:
            if self.transfer_panel.future is not None:
                QTimer.singleShot(120, self.transfer_panel.start)
            else:
                self.transfer_panel.start()

    def build_hospital_exchange(self, start_worker: bool = True) -> None:
        layout = self.page(scroll=True)
        configuration = transfer_configuration()
        if not configuration and start_worker and os.environ.get("SECVERSE_NO_EMBEDDED_RELAY") != "1":
            configuration = self._start_embedded_relay()
        if configuration:
            self.transfer_panel = TransferPanel(self, self.settings.data, configuration)
            self.transfer_panel.transfer_finished.connect(self._on_dispatch_transfer_finished)
            layout.addWidget(self.transfer_panel)
            demo_card, demo_layout = card()
            demo_row = QHBoxLayout()
            demo_row.addWidget(label("Need a closed encounter for a quick hospital handover demo?", "Caption"), 1)
            demo_row.addWidget(self.make_button("Seed closed demo encounter", "file-text",
                                                self._seed_demo_handover_encounters))
            demo_layout.addLayout(demo_row)
            layout.addWidget(demo_card)
            return
        notice, content = card()
        content.addWidget(label("Hospital relay setup", "Section"))
        content.addWidget(label("Start Run SecVerse.bat to use your regular workspace with the local relay. "
                                "Use Run SecVerse.bat --handover-demo for a seeded jury walkthrough.", "Caption"))
        layout.addWidget(notice)
        layout.addStretch()

    def build_diagnostics(self) -> None:
        layout = self.page()
        summary, metrics = card()
        header = QHBoxLayout()
        header.addWidget(label("Local runtime", "Section"), 1)
        self.refresh = self.make_button("Refresh", "activity", lambda: self.worker.submit("diagnostics"))
        self.refresh.setEnabled(False)
        header.addWidget(self.refresh)
        metrics.addLayout(header)
        self.backends = label("Waiting for model startup", "Caption")
        self.system_info = label("Waiting for a hardware snapshot", "Caption")
        metrics.addWidget(self.backends)
        metrics.addWidget(self.system_info)
        layout.addWidget(summary)
        self.details = readout()
        self.details.setAccessibleName("Detailed diagnostics")
        layout.addWidget(self.details, 1)

    def build_settings(self, listen: bool) -> None:
        layout = self.page(scroll=True)
        audio, audio_layout = card()
        header = QHBoxLayout()
        header.addWidget(label("Audio devices (Windows WASAPI)", "Section"), 1)
        header.addWidget(self.make_button("Refresh devices", "activity",
                                          lambda: self.worker.submit("diagnostics")))
        audio_layout.addLayout(header)
        self.inputs, self.outputs = QComboBox(), QComboBox()
        self.inputs.addItem("Default Windows input", None)
        self.outputs.addItem("Default Windows output", None)
        self.inputs.currentIndexChanged.connect(lambda: self.worker.submit("microphone", self.inputs.currentData()))
        self.outputs.currentIndexChanged.connect(lambda: self.worker.submit("speaker", self.outputs.currentData()))
        self.mic_enabled = QCheckBox("Enable wake-word listening")
        self.mic_enabled.setChecked(listen)
        self.mic_enabled.toggled.connect(self.set_microphone)
        suppression = "WebRTC noise suppression active" if self.settings.noise_suppression else "Bypassed (--raw-mic)"
        self.make_settings_grid(audio_layout, (("Microphone", self.inputs), ("Speaker", self.outputs),
                                               ("Voice capture", self.mic_enabled),
                                               ("Audio filter", label(suppression)),
                                               ("Wake phrase", label(self.settings.wake_phrase))))
        layout.addWidget(audio)
        appearance, appearance_layout = card()
        appearance_layout.addWidget(label("Appearance", "Section"))
        self.theme_selector = QComboBox()
        self.theme_selector.addItems(list(THEMES))
        self.theme_selector.setCurrentText(self.theme_name)
        self.motion = QCheckBox("Reduce motion")
        self.motion.setChecked(self.reduced_motion)
        self.theme_selector.currentTextChanged.connect(self.apply_appearance)
        self.motion.toggled.connect(self.apply_appearance)
        self.make_settings_grid(appearance_layout, (("Color theme", self.theme_selector), ("Motion", self.motion)))
        layout.addWidget(appearance)
        storage, storage_layout = card()
        storage_layout.addWidget(label("Local data", "Section"))
        self.make_settings_grid(storage_layout, (("Models", label(str(self.settings.models))),
                                                 ("Encounters", label(str(self.settings.data))),
                                                 ("Audio retention", label("Processed in memory")),
                                                 ("Voice playback", label("Microphone pauses during replies"))))
        layout.addWidget(storage)
        layout.addStretch()

    @staticmethod
    def make_settings_grid(layout, rows) -> None:
        grid = QGridLayout()
        grid.setVerticalSpacing(9)
        grid.setHorizontalSpacing(16)
        for index, (name, widget) in enumerate(rows):
            title = label(name, "Caption")
            title.setBuddy(widget)
            grid.addWidget(title, index, 0)
            grid.addWidget(widget, index, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

    def connect_worker(self) -> None:
        worker = self.worker
        worker.state.connect(self.set_voice_state)
        worker.wake_detected.connect(self.show_wake)
        worker.level.connect(self.input_level)
        worker.output_level.connect(self.output_level)
        worker.problem.connect(self.show_problem)
        worker.ready.connect(self.ready)
        worker.clinical_status.connect(self._update_clinical_backend_label)
        worker.snapshot.connect(self.update_snapshot)
        worker.simulator_preview.connect(self.update_simulator_preview)
        worker.records.connect(self.update_records)
        worker.transcript.connect(self.add_transcript)
        worker.response.connect(self.assistant_reply.setPlainText)
        worker.diagnostics.connect(self.update_diagnostics)
        worker.report.connect(self.show_report)
        worker.export_failed.connect(lambda error: self.report_status.setText(f"Export failed. {error}"))
        worker.manual_preview.connect(self.manual_preview_ready)
        worker.manual_saved.connect(self.manual_edit_saved)
        worker.entry_deleted.connect(self.manual_entry_deleted)
        worker.manual_error.connect(self.manual_edit_error)
        worker.print_report.connect(self.print_voice)
        worker.history.connect(self.show_history)

    def ready(self, detail: dict) -> None:
        self.models_ready = True
        self._runtime_detail = dict(detail)
        self.offline.setText("Offline ready")
        self.backends.setText(
            f"Whisper {detail['whisper'].upper()}  ·  {detail['clinical']}  ·  {detail['audio']}"
        )
        self.refresh.setEnabled(True)
        self.refresh_simulator()
        self.refresh_voice()
        self._refresh_manual_controls()
        self.inspect_event()
        if detail.get("fallback"):
            self.show_problem("Whisper fell back to CPU. " + detail["fallback"])

    def _update_clinical_backend_label(self, status: str) -> None:
        detail = getattr(self, "_runtime_detail", None)
        if detail:
            detail["clinical"] = status
            self.backends.setText(
                f"Whisper {detail['whisper'].upper()}  ·  {detail['clinical']}  ·  {detail['audio']}"
            )

    def set_voice_state(self, state: str) -> None:
        self.voice_state = state
        self.wake_timer.stop()
        if state == "Runtime unavailable":
            self.models_ready = False
            self.offline.setText("Runtime unavailable")
            self.connect_button.setEnabled(False)
        self.refresh_voice()

    def show_wake(self) -> None:
        self.wake_timer.start(680)
        self.refresh_voice()

    def refresh_voice(self) -> None:
        state = self.voice_state
        mode = "idle"
        tone = "accent"
        if self.wake_timer.isActive():
            title, detail, mode = "Wake word detected", "Speak when ready", "input"
        elif state.startswith("Speaking"):
            title, detail, mode, tone = "Speaking", "Microphone paused for playback", "output", "speaking"
        elif state.startswith("Verification"):
            title, detail, mode, tone = "Awaiting confirmation", "Confirm, correct or defer the entry aloud", "input", "attention"
        elif state.startswith(("Transcribing", "Processing")):
            title, detail, tone = "Processing speech", "Transcribing locally & extracting clinical events", "processing"
        elif state.startswith("Reply queued"):
            title, detail, tone = "Preparing reply", "Microphone buffering", "processing"
        elif state.startswith(("Runtime unavailable", "Waiting for microphone")):
            title, detail, tone = "Needs attention", state, "danger"
        elif state.startswith(("Loading", "Initializing", "Finishing", "Printing")):
            title, detail, tone = ("Printing" if state.startswith("Printing") else "Starting up"), state, "processing"
        elif self.clarification and state != "Speech detected":
            title, detail, tone = "Clarification needed", "Repeat or clarify your last request", "attention"
            mode = "input" if state.endswith(" listening") and not state.startswith("Wake-word") else "idle"
        elif self.current and self.current["status"] == "closed" and state != "Speech detected":
            title, detail, tone = "Encounter completed", "Open Handover to review the report", "positive"
            mode = "input" if state.startswith("Follow-up") else "idle"
        elif state.startswith(("Encounter listening", "Follow-up listening", "Speech detected")):
            title, detail, mode = "Listening", "Speak naturally" if state != "Speech detected" else "Speech detected", "input"
        elif state == "Microphone off":
            title, detail, tone = "Microphone off", "Type commands below or enable mic in Settings", "muted"
        elif state.startswith("Paused"):
            title, detail, tone = "Documentation paused", f"Say “{self.settings.wake_phrase}” to resume", "attention"
        else:
            title, detail = "Standby", f"Say “{self.settings.wake_phrase}” to begin"
        for title_widget, detail_widget, listen, stop in self.voice_panels:
            title_widget.setText(title)
            title_widget.setStyleSheet(f"color: {self.theme[tone]};")
            detail_widget.setText(detail)
            listen.setEnabled(self.models_ready and self.mic_enabled.isChecked() and mode != "output")
            stop.setEnabled(mode == "output")
        for wave in self.level_widgets:
            wave.set_mode(mode, tone)

    def set_microphone(self, enabled: bool) -> None:
        self.worker.submit("toggle_mic", enabled)
        self.refresh_voice()

    def show_problem(self, message: str) -> None:
        self.warning.setText(message)
        self.notice.show()

    def input_level(self, level: int) -> None:
        for wave in self.level_widgets:
            wave.set_level(level, "input")

    def output_level(self, level: int) -> None:
        for wave in self.level_widgets:
            wave.set_level(level, "output")

    def submit_sample(self) -> None:
        text = self.sample.text().strip()
        if text:
            self.worker.submit("sample", text)
            self.sample.clear()

    def add_transcript(self, evidence: dict) -> None:
        self.clarification = False
        stamp = local_clock(evidence.get("captured_at") or evidence.get("transcribed_at"))
        self.voice_log.appendPlainText(f"{stamp}\n{evidence['text']}\n")
        metrics = [f"Whisper {evidence.get('elapsed_ms', 0)} ms"]
        if evidence.get("clinical_and_store_ms") is not None:
            metrics.append(f"Clinical NER {evidence['clinical_and_store_ms']} ms")
        if evidence.get("capture_to_reply_ms") is not None:
            metrics.append(f"Speech end to reply {evidence['capture_to_reply_ms']} ms")
        device = evidence.get("device", "CPU").upper()
        self.backends.setText(
            f"Whisper {device}  ·  4 clinical NER models / CPU\nLast turn  ·  {'  /  '.join(metrics)}"
        )

    def tick(self) -> None:
        if self.dispatch.running:
            self.dispatch.step(1.0)
            self.refresh_dispatch()
        record = self.current
        duration = ""
        if record:
            started = datetime.fromisoformat(record["started_at"])
            end = datetime.fromisoformat(record["closed_at"]) if record["closed_at"] else datetime.now(timezone.utc)
            duration = str(max(end - started, timedelta())).split(".")[0]
            self.encounter_clock.setText(f"Opened {local_clock(record['started_at'])}  ·  {duration}")
        else:
            self.encounter_clock.clear()
        timeline_record = self.timeline_override or record
        if self.timeline_override:
            self.timeline_status.setText(f"{timeline_record['patient']['id']}  /  {timeline_record['status'].capitalize()}")
        elif timeline_record:
            self.timeline_status.setText(f"{record['patient']['id']}  /  {record['status'].capitalize()}  /  {duration}")
        else:
            self.timeline_status.setText("Waiting for an encounter")
        if self.preview_samples is not None or (record and record["simulator_connected"]):
            mode = "Simulator preview · samples are not saved" if self.preview_samples is not None else "Simulated monitor connected"
            source = self.last_device_sample
            if record and record["status"] == "paused" and self.preview_samples is None:
                status = "Documentation paused"
            elif source:
                age = max(0, round((datetime.now(timezone.utc) - source).total_seconds()))
                stale = age > max(5, self.settings.simulator_interval_seconds * 2.5)
                status = f"{'Stale sample' if stale else 'Latest sample'} {age}s ago"
            else:
                status = "Waiting for first sample"
            self.monitor_status.setText(f"{mode}  ·  {status}")
        else:
            can_record = bool(record and record["status"] != "closed")
            self.monitor_status.setText("Simulated monitor disconnected" if can_record else
                                        "No open encounter · Connect simulator to preview samples")

    @staticmethod
    def event_row(event: dict, capture_times: dict) -> dict:
        verification = event["verification"]
        tone = {"confirmed": "positive", "rejected": "danger", "superseded": "muted"}.get(verification, "attention")
        kind = event["kind"]
        symbol = EVENT_ICONS.get(kind, "clipboard-list")
        title = "Clinical observation" if kind in {"observation", "finding"} else kind.capitalize()
        if event["fields"].get("category") == "reaction":
            title, symbol = "Reported reaction", "triangle-alert"
        elif any(item["type"] == "reportedly_associated_with" for item in event.get("relationships", ())):
            title, symbol = "Reported association", "triangle-alert"
        if event.get("supersedes") or event.get("replaces_draft"):
            title = "Correction · " + title
        status = verification.capitalize()
        if verification == "confirmed" and (event["assertion"] in {"unknown", "uncertain"} or event["unresolved"]):
            tone, status = "attention", "Confirmed wording · uncertain"
        return {
            "id": event["id"], "kind": title, "icon": symbol, "status": status, "tone": tone,
            "time": clinical_clock(event, capture_times.get(event.get("utterance_id")), local=True),
            "summary": describe(event).strip(),
        }

    def update_snapshot(self, record) -> None:
        self.current = record
        events = record["events"] if record else []
        documented = [event for event in events if event["kind"] != "device" and event["verification"] != "deleted"]
        simulated = [event for event in events if event["kind"] == "device"]
        self.export_button.setEnabled(bool(record or self.saved.currentItem()))
        patient = record["patient"] if record else {}
        self.patient_name.setText(patient.get("name") or patient.get("id") or "No open encounter")
        demographics = []
        if record:
            demographics = [record["status"].capitalize(), patient["id"]]
            if patient.get("age"):
                demographics.append(f"Age {patient['age']}")
        self.encounter_meta.setText("  ·  ".join(demographics) if demographics else
                                    f"Say “{self.settings.wake_phrase}” to start")
        capture_times = utterance_capture_times(record or {})
        rows = {event["id"]: self.event_row(event, capture_times) for event in documented}
        waiting = [event for event in documented if event["verification"] in PENDING]
        self.recent.set_rows([rows[event["id"]] for event in reversed(documented[-8:])])
        self.pending.set_rows([rows[event["id"]] for event in waiting])
        self.empty_recent.setVisible(not documented)
        self.confirmation_title.setText(f"Awaiting confirmation ({len(waiting)})" if waiting else "Awaiting confirmation")
        self.confirmation_hint.setText("Review aloud or use Clinical timeline buttons" if waiting
                                       else "No entries awaiting confirmation")
        self.update_timeline()
        self.update_vitals(documented, simulated, capture_times)
        self.refresh_simulator()
        self.tick()
        self.refresh_voice()
        self._refresh_manual_controls()
        if record and record.get("status") == "closed" and report_status(record) == "REVIEWED":
            key = (record["id"], record.get("revision", 0))
            if (key != self._last_auto_transferred_key and hasattr(self, "auto_transfer_check")
                    and self.auto_transfer_check.isChecked() and self.transfer_panel is not None):
                existing = self.transfer_panel.rows.get(record["id"])
                facility_code = (existing["facility"] if existing else
                                 self.transfer_panel.facility.currentData() if self.transfer_panel.facility.currentData() else
                                 self.dispatch.handover_target(self.selected_call_id, self.selected_hospital_id)[1]
                                 if self._dispatch_routed else None)
                if facility_code:
                    self._last_auto_transferred_key = key
                    self.transfer_panel.send_and_deliver(encounter_id=record["id"], facility_code=facility_code)
        utterances = record.get("utterances", ()) if record else ()
        latest = utterances[-1]["id"] if utterances else None
        entities = sorted({(part["kind"].capitalize(), part["label"], part["text"])
                           for item in documented if latest and item.get("utterance_id") == latest
                           for part in item.get("entities", ())})
        fill_table(self.voice_entities, entities)

    def _refresh_manual_controls(self) -> None:
        ready = hasattr(self.worker, "service") or self.models_ready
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
        timeline_active = self.timeline_override is None and open_enc and has_pending
        for button in (self.timeline_read_btn, self.timeline_confirm_btn, self.timeline_confirm_all_btn,
                       self.timeline_reject_btn, self.timeline_defer_btn):
            button.setEnabled(ready and timeline_active)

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
        _, event = self.timeline_selection()
        event_id = event["id"] if event else None
        self.worker.submit("manual_review", (event_id, intent, speak_reply))

    def animate_vital(self, widget: QLabel) -> None:
        prior = self.metric_animations.pop(widget, None)
        if prior:
            prior.stop()
            prior.deleteLater()
        if self.reduced_motion or not widget.isVisible():
            widget.setGraphicsEffect(None)
            return
        effect = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(effect)
        animation = QPropertyAnimation(effect, b"opacity", widget)
        animation.setStartValue(.62)
        animation.setEndValue(1.0)
        animation.setDuration(175)
        self.metric_animations[widget] = animation

        def clean():
            if self.metric_animations.get(widget) is animation:
                self.metric_animations.pop(widget)
                widget.setGraphicsEffect(None)
            animation.deleteLater()

        animation.finished.connect(clean)
        animation.start()

    def update_vitals(self, documented: list, simulated: list, capture_times: dict) -> None:
        voice = {}
        recorded_rows = []
        for event in documented:
            if event["kind"] == "vital":
                time = clinical_clock(event, capture_times.get(event.get("utterance_id")), local=True)
                recorded_rows.append((time, event["label"], self.vital_reading(event), event["verification"].capitalize()))
                if event["verification"] not in {"rejected", "superseded"}:
                    voice[VITAL_LABELS.get(event["label"].casefold(), event["label"].capitalize())] = event
        fill_table(self.documented_vitals, list(reversed(recorded_rows)))
        monitor = {event["label"]: event for event in simulated}
        for name, (value, provenance, last) in self.vitals.items():
            event = voice.get(name) or monitor.get(name)
            if event is None:
                value.setText("—")
                provenance.setText("Awaiting reading")
                self.vitals[name] = (value, provenance, None)
                continue
            reading = self.vital_reading(event)
            state = "SIMULATED" if event["kind"] == "device" else event["verification"].capitalize()
            if event["kind"] == "vital" and event["verification"] == "confirmed" and (
                    event["unresolved"] or event["assertion"] in {"unknown", "uncertain"}):
                state = "Unresolved"
            source = f"{state}  ·  {local_clock(event['clinical_time'])}" if event.get("clinical_time") else state
            value.setText(reading)
            provenance.setText(source)
            self.vitals[name] = (value, provenance, reading)
            if last != reading:
                self.animate_vital(value)

    @staticmethod
    def vital_reading(event: dict) -> str:
        value = event["fields"].get("value")
        return f"{value} {event['fields'].get('unit', '')}".strip() if value is not None else "Unavailable"

    def update_trace(self) -> None:
        self.trace.set_samples([event for event in getattr(self, "monitor_events", ())
                                if event["label"] == self.graph_metric.currentText()])

    def update_simulator_preview(self, samples: list | None) -> None:
        self.preview_samples = samples
        self.refresh_simulator()
        self.tick()

    def refresh_simulator(self) -> None:
        preview = self.preview_samples is not None
        record = self.current or {}
        self.monitor_events = self.preview_samples if preview else [
            event for event in record.get("events", ()) if event["kind"] == "device"
        ]
        self.last_device_sample = (datetime.fromisoformat(self.monitor_events[-1]["received_at"])
                                   if self.monitor_events else None)
        connected = preview or record.get("simulator_connected", False)
        self.connect_button.setText("Disconnect simulator" if connected else "Connect simulator")
        self.connect_button.setEnabled(self.models_ready)
        source = "PREVIEW" if preview else "SIMULATED"
        latest = {}
        samples = []
        for event in self.monitor_events:
            label_text = event["label"]
            reading = self.vital_reading(event)
            time = local_clock(event["clinical_time"])
            latest[label_text] = (label_text, reading, time, event["simulation"]["signal_quality"].capitalize(), source)
            samples.append((time, label_text, reading, source))
        fill_table(self.device_table, list(latest.values()))
        fill_table(self.device_history, list(reversed(samples)))
        self.update_trace()

    def toggle_simulator(self) -> None:
        connected = self.preview_samples is not None or bool(self.current and self.current["simulator_connected"])
        active_id = self.current["id"] if self.current and self.current["status"] != "closed" else None
        self.worker.submit("simulator", (active_id, not connected))

    def open_event(self, item: QListWidgetItem) -> None:
        identifier = item.data(Qt.ItemDataRole.UserRole)["id"]
        self.show_current_timeline()
        self.navigate(TIMELINE_PAGE)
        self.select_timeline_entry(identifier)

    def update_timeline(self) -> None:
        record = self.timeline_override or self.current or {}
        captured = utterance_capture_times(record)
        events = [event for event in record.get("events", ())
                  if event["kind"] != "device" and event["verification"] != "deleted"]
        self.timeline.set_rows([self.event_row(event, captured) for event in sorted(events, key=timeline_order)])
        self.empty_timeline.setVisible(not events)
        self.current_timeline_button.setVisible(self.timeline_override is not None)
        self.inspect_event()

    def show_current_timeline(self) -> None:
        if self.timeline_override:
            self.timeline_override = None
            self.saved.setCurrentRow(-1)
            self.update_timeline()
            self.tick()
            self._refresh_manual_controls()

    def select_timeline_entry(self, identifier: str) -> None:
        for index, row in enumerate(self.timeline.rows):
            if row["id"] == identifier:
                self.timeline.setCurrentRow(index)
                self.timeline.scrollToItem(self.timeline.item(index))
                self.inspect_event()
                break

    def timeline_selection(self) -> tuple[dict, dict | None]:
        selected = self.timeline.currentItem()
        identifier = selected.data(Qt.ItemDataRole.UserRole)["id"] if selected else None
        record = self.timeline_override or self.current or {}
        event = next((item for item in record.get("events", ()) if item["id"] == identifier), None)
        return record, event

    def inspect_event(self) -> None:
        record, event = self.timeline_selection()
        self.edit_button.setEnabled(event is not None and self.models_ready)
        self.delete_button.setEnabled(event is not None and self.models_ready)
        self.raw_button.setEnabled(event is not None)
        self.raw_button.setText("Show transcript" if self.raw_button.isChecked() else "Show raw evidence")
        if event is None:
            self.evidence_status.setText("Select an entry to review its source.")
            self.evidence_panel.clear()
            return
        utterance = next((item for item in record["utterances"] if item["id"] == event.get("utterance_id")), {})
        originals = {item["id"]: item for item in record["events"]}
        original = originals.get(event.get("replaces_draft") or event.get("supersedes"))
        corrections = [item for item in record["events"]
                       if event["id"] in (item.get("replaces_draft"), item.get("supersedes"))]
        self.evidence_status.setText(f"{event['label']}  ·  {event['verification'].capitalize()}")
        if self.raw_button.isChecked():
            evidence = {"transcript": utterance.get("transcript"), "raw_asr": utterance.get("asr", {}).get("raw_text"),
                        "captured_at": utterance.get("captured_at"), "entry": event,
                        "original_entry": original, "corrections": corrections}
            self.evidence_panel.setPlainText(json.dumps(evidence, indent=2, ensure_ascii=False))
            return
        source = "Manual correction" if utterance.get("source") == "manual_edit" else "Transcript"
        lines = [source, utterance.get("transcript") or event["text"], "",
                 "Recorded detail", describe(event), "",
                 f"Clinical time  ·  {clinical_clock(event, utterance.get('captured_at'), local=True)}",
                 f"Assertion  ·  {event['assertion'].replace('_', ' ').capitalize()}"]
        if event.get("reported_by"):
            lines.append(f"Reported by  ·  {event['reported_by']}")
        if event["unresolved"]:
            lines.append("Unresolved  ·  " + ", ".join(item.replace("_", " ") for item in event["unresolved"]))
        if suggestion := event.get("medication_identity", {}).get("suggestion"):
            lines.append(f"Possible spelling  ·  {suggestion}. Verify the name before applying it.")
        if original:
            lines.extend(("", "Corrected entry", f"v{original['version']}  ·  {describe(original)}"))
        if corrections:
            lines.extend(("", "Revisions", *(f"v{item['version']}  ·  {item['verification'].capitalize()}  ·  {describe(item)}"
                                              for item in corrections)))
        self.evidence_panel.setPlainText("\n".join(lines))

    def edit_current_entry(self) -> None:
        record, entry = self.timeline_selection()
        if not entry or not self.models_ready or self.entry_editor:
            return
        editor = EntryEditor(record, entry, self)
        editor.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        editor.review_requested.connect(lambda request: self.worker.submit("preview_edit", request))
        editor.save_requested.connect(lambda review: self.worker.submit("save_edit", review))
        editor.finished.connect(self.release_entry_editor)
        self.entry_editor = editor
        editor.open()

    def delete_current_entry(self) -> None:
        record, entry = self.timeline_selection()
        if not entry or not self.models_ready or self.entry_editor:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Delete clinical entry")
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText("Delete this entry from the encounter?")
        dialog.setInformativeText(describe(entry) + "\n\nThe audit history will retain this change.")
        remove = dialog.addButton("Delete entry", QMessageBox.ButtonRole.DestructiveRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.exec()
        if dialog.clickedButton() == remove:
            self.worker.submit("delete_entry", (record["id"], entry["id"]))

    def release_entry_editor(self) -> None:
        self.entry_editor = None

    def manual_preview_ready(self, preview) -> None:
        if self.entry_editor:
            self.entry_editor.show_review(preview)

    def manual_edit_error(self, edit, message: str) -> None:
        if self.entry_editor:
            self.entry_editor.show_error(edit, message)

    def manual_edit_saved(self, record: dict, entry_id: str) -> None:
        if self.entry_editor:
            self.entry_editor.accept()
        self.refresh_after_entry_change(record, "Encounter edited")
        self.select_timeline_entry(entry_id)

    def manual_entry_deleted(self, record: dict) -> None:
        self.refresh_after_entry_change(record, "Entry deleted")

    def refresh_after_entry_change(self, record: dict, status: str) -> None:
        if self.timeline_override and self.timeline_override["id"] == record["id"]:
            self.timeline_override = record
        self.update_timeline()
        self.tick()
        selected = self.saved.currentItem()
        if selected and selected.data(Qt.ItemDataRole.UserRole) == record["id"]:
            self.select_history(selected, None)
        if self.report_encounter_id == record["id"]:
            self.latest_path = None
            self.preview_request = None
            self.preview_image = None
            self.preview.setText("Generate a new handover to reflect the change.")
            self.report_tabs.setTabEnabled(1, False)
            self.report_pages = self.report_index = 0
            self.update_report_paging()
            for button in (self.reports_open, self.reports_print, self.report_data):
                button.setEnabled(False)
            self.report_status.setText(f"{status}. Generate a new handover.")
        if self.transfer_panel:
            if self.transfer_panel.future is not None:
                QTimer.singleShot(120, self.transfer_panel.start)
            else:
                self.transfer_panel.start()

    # ── 112 Operator Dispatch & Live Map ──────────────────────────────────────────────────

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

    def simulate_112_call(self) -> None:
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
            self._dispatch_routed = True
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
                self._dispatch_routed = True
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
            self._dispatch_routed = True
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
            self._dispatch_routed = True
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
            hosp = self.dispatch.find_hospital(ref_call.hospital_id) or nearest_h
            self.dispatch_detail.setText(
                f"{ref_call.call_id} ({ref_call.priority})  •  {ref_call.location}  •  "
                f"Unit: {ref_call.assigned_unit_id or 'None'}  •  Dest: {hosp.name} ({nearest_km:.1f} km, ~{nearest_eta} min)"
            )
        else:
            self.dispatch_detail.setText("No active 112 calls in queue. Click '+ 112 Call' to test dispatch.")
        self._sync_dispatch_handover()
        self.dispatch_map.set_state(self.dispatch, self.selected_call_id, self.selected_unit_id, self.selected_hospital_id)

    def _latest_reviewed_closed_encounter(self) -> dict | None:
        if (self.current and self.current.get("status") == "closed"
                and self.current.get("patient", {}).get("synthetic")
                and "events" in self.current):
            if report_status(self.current) == "REVIEWED":
                self._reviewed_closed_cache[self.current["id"]] = True
                return self.current
            self._reviewed_closed_cache[self.current["id"]] = False
        store: Store | None = None
        for record in self.record_list:
            if not record or record.get("status") != "closed" or not record.get("patient", {}).get("synthetic"):
                continue
            identifier = record["id"]
            if "events" in record:
                if report_status(record) == "REVIEWED":
                    return record
                continue
            if identifier in self._reviewed_closed_cache:
                if self._reviewed_closed_cache[identifier]:
                    return record
                continue
            store = store or (self.worker.service.store if hasattr(self.worker, "service") else Store(self.settings.data))
            try:
                full = store.get(identifier)
            except (KeyError, ValueError, sqlite3.Error):
                continue
            reviewed = report_status(full) == "REVIEWED"
            self._reviewed_closed_cache[identifier] = reviewed
            if reviewed:
                return full
        return None

    def _sync_dispatch_handover(self) -> None:
        hosp, facility_code = self.dispatch.handover_target(self.selected_call_id, self.selected_hospital_id)
        mode_name, mode = FACILITIES[facility_code]
        target_label = f"{hosp.name} ({mode.upper()})" if hosp else f"{mode_name} ({mode.upper()})"
        if self.transfer_panel and hosp and self._dispatch_routed:
            self.transfer_panel.set_dispatch_destination(hosp.name, facility_code)
        closed = self._latest_reviewed_closed_encounter()
        if not self.transfer_panel:
            self.cad_handover_btn.setEnabled(False)
            self.dispatch_handover_status.setText(f"Target: {target_label}  ·  Start relay to send handover")
            return
        self.cad_handover_btn.setEnabled(closed is not None)
        if closed:
            row = self.transfer_panel.rows.get(closed["id"])
            if row:
                state_text = self.transfer_panel.STATES.get(row["state"], row["state"])
                receipt = f"  ·  {row['message']}" if row.get("message") else ""
                self.dispatch_handover_status.setText(
                    f"Handover {closed['patient']['id']} → {FACILITIES[row['facility']][0]}: {state_text}{receipt}"
                )
            else:
                self.dispatch_handover_status.setText(
                    f"Ready: {closed['patient']['id']} → {target_label}"
                )
        elif self.current and self.current.get("status") != "closed":
            self.dispatch_handover_status.setText(
                f"Active {self.current['patient']['id']} → {target_label} (auto-sends on encounter close)"
            )
        else:
            self.dispatch_handover_status.setText(
                f"Target: {target_label}  ·  Close a reviewed encounter to send handover"
            )

    def send_dispatch_handover(self) -> None:
        if not self.transfer_panel:
            return
        closed = self._latest_reviewed_closed_encounter()
        if not closed:
            self.show_problem("Close and confirm a synthetic encounter before sending its hospital handover.")
            return
        hosp, facility_code = self.dispatch.handover_target(self.selected_call_id, self.selected_hospital_id)
        existing = self.transfer_panel.rows.get(closed["id"])
        target_facility = existing["facility"] if existing else facility_code
        hosp_name = hosp.name if hosp else FACILITIES[target_facility][0]
        self.dispatch_handover_status.setText(f"Sending {closed['patient']['id']} to {hosp_name}…")
        self.transfer_panel.send_and_deliver(encounter_id=closed["id"], facility_code=target_facility)

    def _on_dispatch_transfer_finished(self, encounter_id: str, row, error: str) -> None:
        if error:
            self.dispatch_handover_status.setText(f"Handover transfer issue: {error}")
        self._sync_dispatch_handover()

    # ── Records, Reports & Diagnostics ───────────────────────────────────────────────────

    def update_records(self, incoming) -> None:
        if isinstance(incoming, list):
            if incoming == self.record_list:
                return
            self.record_list = incoming
            self._reviewed_closed_cache.clear()
            self._sync_dispatch_handover()
        current = self.saved.currentItem()
        selected = current.data(Qt.ItemDataRole.UserRole) if current else None
        self.saved.blockSignals(True)
        self.saved.clear()
        self.saved.setCurrentRow(-1)
        query = self.filter.text().casefold().strip()
        for record in self.record_list:
            text = f"{record['patient']['id']}  ·  {record['status'].capitalize()}\n{local_clock(record['started_at'])}"
            if query and query not in (text + record["id"]).casefold():
                continue
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, record["id"])
            self.saved.addItem(item)
            if record["id"] == selected:
                self.saved.setCurrentItem(item)
        self.saved.blockSignals(False)
        if selected and not self.saved.currentItem():
            self.select_history(None, None)

    def select_history(self, item, previous) -> None:
        self.history_record = None
        self.history_path = None
        self.history_button.setEnabled(False)
        self.history_entries_button.setEnabled(False)
        self.export_button.setEnabled(bool(item or self.current))
        fill_table(self.history_table, [])
        if item:
            self.history_status.setText("Loading audit history…")
            self.worker.submit("history", item.data(Qt.ItemDataRole.UserRole))
        else:
            self.history_status.setText("Select an encounter to view its audit history.")

    def show_history(self, record: dict, audit: list, path) -> None:
        item = self.saved.currentItem()
        if item and item.data(Qt.ItemDataRole.UserRole) == record["id"]:
            self.history_record = record
            self.history_status.setText(f"{record['patient']['id']}  ·  {len(audit)} audit entries")
            fill_table(self.history_table, [(local_clock(event["at"]), event["action"].replace("_", " ").capitalize())
                                            for event in reversed(audit)])
            self.history_path = path
            self.history_button.setEnabled(bool(path))
            self.history_entries_button.setEnabled(True)

    def open_history_entries(self) -> None:
        if self.history_record:
            if self.current and self.current["id"] == self.history_record["id"]:
                self.timeline_override = None
            else:
                self.timeline_override = self.history_record
            self.update_timeline()
            self.tick()
            self._refresh_manual_controls()
            self.navigate(TIMELINE_PAGE)

    @staticmethod
    def _populate_audio_combo(combo: QComboBox, default_label: str, devices: list[dict], preferred: int | None) -> None:
        selected = combo.currentData() if combo.count() > 1 else preferred
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(default_label, None)
        for device in devices:
            tag = "  •  System default" if device.get("default") else ""
            combo.addItem(f"{device['name']}{tag}", device["index"])
        combo.setCurrentIndex(max(0, combo.findData(selected)))
        combo.blockSignals(False)

    def update_diagnostics(self, payload: dict) -> None:
        self.details.setPlainText(json.dumps(payload, indent=2, ensure_ascii=False))
        cpu = payload.get("cpu_usage_pct")
        ram = payload.get("ram_used_mib")
        capacity = payload.get("ram_total_mib")
        parts = []
        if cpu is not None:
            parts.append(f"CPU {cpu}%")
        if ram is not None and capacity:
            parts.append(f"System memory {ram / 1024:.1f} / {capacity / 1024:.1f} GB")
        gpu = payload.get("gpu_driver_compute_vram_total_vram_used_temp")
        if gpu:
            parts.append(gpu.split(",")[0])
        self.system_info.setText("  ·  ".join(parts) if parts else "Hardware snapshot unavailable")
        self._populate_audio_combo(self.inputs, "Default Windows input",
                                   payload.get("audio_inputs", []), self.settings.microphone)
        self._populate_audio_combo(self.outputs, "Default Windows output",
                                   payload.get("audio_outputs", []), self.settings.speaker)

    def export_current(self) -> None:
        self.report_status.setText("Generating handover…")
        selected = self.saved.currentItem()
        target = (self.timeline_override["id"] if self.timeline_override else
                  selected.data(Qt.ItemDataRole.UserRole) if selected else None)
        self.worker.submit("export", target)

    def open_transfer(self) -> None:
        self.navigate(HOSPITAL_EXCHANGE_PAGE)
        if not self.transfer_panel:
            return
        selected = self.saved.currentItem()
        target = (self.report_encounter_id or
                  (self.timeline_override["id"] if self.timeline_override else
                   selected.data(Qt.ItemDataRole.UserRole) if selected else
                   self.current["id"] if self.current else None))
        self.transfer_panel.focus_encounter(target)

    def show_report(self, export) -> None:
        self.latest_path = export.folder / "handover.pdf"
        self.report_encounter_id = export.encounter_id
        self.report_status.setText(f"{export.status}  ·  PDF and structured files saved")
        self.report_index = 0
        self.report_pages = 0
        self.preview_image = None
        self.preview_request = None
        self.report_tabs.blockSignals(True)
        self.report_tabs.setTabEnabled(1, (export.folder / "supplement.pdf").is_file())
        self.report_tabs.setCurrentIndex(0)
        self.report_tabs.blockSignals(False)
        for button in (self.reports_open, self.reports_print, self.report_data):
            button.setEnabled(True)
        self.update_report_paging()
        self.preview.setText("Open Handover to preview the exported report.")
        if self.stack.currentIndex() == HANDOVER_PAGE:
            self.request_preview()

    def report_tab_changed(self, index: int) -> None:
        self.report_index = 0
        self.report_pages = 0
        self.update_report_paging()
        self.request_preview()

    def change_report_page(self, offset: int) -> None:
        if 0 <= self.report_index + offset < self.report_pages:
            self.report_index += offset
            self.request_preview()

    def update_report_paging(self) -> None:
        self.page_count.setText(f"Page {self.report_index + 1} of {self.report_pages}" if self.report_pages else "")
        self.prev_page.setEnabled(self.report_index > 0)
        self.next_page.setEnabled(self.report_index + 1 < self.report_pages)

    def report_path(self) -> Path | None:
        if self.latest_path:
            return self.latest_path.with_name("supplement.pdf") if self.report_tabs.currentIndex() == 1 else self.latest_path
        return None

    def request_preview(self) -> None:
        path = self.report_path()
        if path is None:
            return
        request = ("preview", path, self.report_index)
        if request == self.preview_request:
            return
        self.preview_request = request
        self.preview_image = None
        self.preview.setText("Preparing PDF preview…")
        self.update_report_paging()
        scale = min(2.5, max(1.45, self.devicePixelRatioF() * 1.1))
        self.start_document_job(request, lambda: preview_page(path, request[2], scale))

    def start_document_job(self, request, task) -> None:
        job = DocumentJob(request, task)
        job.signals.finished.connect(self.document_finished)
        self.documents.start(job)

    def document_finished(self, request, result, error: str) -> None:
        operation = request[0]
        if operation == "preview":
            if request != self.preview_request:
                return
            if error:
                self.preview_request = None
                self.preview.setText("Preview unavailable. Open the PDF from the export folder.")
                return
            self.preview_image, self.report_pages = result
            self.update_report_paging()
            self.display_preview()
            self.preview_scroll.verticalScrollBar().setValue(0)
        else:
            message = result if not error else f"Print failed. The PDF was saved locally. {error}"
            self.report_status.setText(message)
            self.reports_print.setEnabled(True)
            if operation == "voice_print":
                self.worker.submit("print_result", message)

    def display_preview(self) -> None:
        if self.preview_image is None:
            return
        ratio = self.devicePixelRatioF()
        width = min(685, max(160, self.preview_scroll.viewport().width() - 52))
        if self.zoom.currentIndex() == 0:
            fitted = (self.preview_scroll.viewport().height() - 35) * self.preview_image.width() / self.preview_image.height()
            width = min(width, max(160, fitted))
        pixmap = QPixmap.fromImage(self.preview_image.scaledToWidth(round(width * ratio),
                                                                    Qt.TransformationMode.SmoothTransformation))
        pixmap.setDevicePixelRatio(ratio)
        self.preview.setPixmap(pixmap)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(0, self.display_preview)

    @staticmethod
    def open_path(path: Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def open_export(self) -> None:
        if self.latest_path:
            self.open_path(self.latest_path.parent)

    def open_data(self, filename: str) -> None:
        if self.latest_path:
            self.open_path(self.latest_path.with_name(filename))

    def open_history(self) -> None:
        if self.history_path:
            self.open_path(self.history_path)

    def print_current(self) -> None:
        path = self.report_path()
        if path:
            self.start_print(path, "print")

    def print_voice(self, path: str) -> None:
        self.start_print(Path(path), "voice_print")

    def start_print(self, path: Path, operation: str) -> None:
        self.reports_print.setEnabled(False)
        self.report_status.setText(f"Submitting {path.stem} to the printer…")
        self.start_document_job((operation, path), lambda: print_pdf(path))

    def closeEvent(self, event: QCloseEvent) -> None:
        self.worker.stop.set()
        self.worker.interrupt_playback()
        self.dispatch_map.shutdown()
        self.map_executor.shutdown(wait=False, cancel_futures=True)
        if self._embedded_relay is not None:
            try:
                self._embedded_relay.shutdown()
                self._embedded_relay.server_close()
            except OSError:
                pass
            self._embedded_relay = None
        transfer_stopped = self.transfer_panel is None or self.transfer_panel.stop()
        if self.worker.isRunning() or self.documents.activeThreadCount() or not transfer_stopped:
            self.setEnabled(False)
            self.offline.setText("Finishing local work")
            event.ignore()
            QTimer.singleShot(200, self.close)
        else:
            event.accept()
