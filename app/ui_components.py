from __future__ import annotations

import math
from collections import deque
from functools import lru_cache
from pathlib import Path
from string import Template

from PySide6.QtCore import QPointF, QRectF, QSize, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame, QLabel, QListWidget, QListWidgetItem, QStyledItemDelegate, QStyle, QVBoxLayout, QWidget,
)

THEMES = {
    "Dark": dict(window="#101820", rail="#0d141b", surface="#16212b", raised="#1b2936", border="#2b3b49",
                 ink="#edf4f8", muted="#a2b3c3", accent="#80e6e3", action="#95eeeb", on_action="#13282a",
                 active="#1d383f", positive="#86dec0", attention="#f4cd89", danger="#ffa8ac",
                 processing="#a5bdff", speaking="#c9b2ff", quiet="#263744", shadow="#090f16"),
    "Light": dict(window="#ecf2f6", rail="#f7fafc", surface="#ffffff", raised="#f2f7fa", border="#cddbe5",
                  ink="#162b3a", muted="#465d70", accent="#006e76", action="#087079", on_action="#ffffff",
                  active="#dceff0", positive="#176b53", attention="#805112", danger="#9b2e45",
                  processing="#2e52a1", speaking="#66419f", quiet="#d7e4ec", shadow="#ccdae0"),
}
ICON_ROOT = Path(__file__).resolve().parents[1] / "assets" / "ui" / "lucide"


def stylesheet(theme: dict) -> str:
    return Template("""
    QMainWindow, QWidget#Workspace, QDialog#EntryEditor { background: $window; }
    QWidget { color: $ink; font-family: 'Segoe UI'; font-size: 14px; }
    QFrame#Sidebar { background: $rail; border-right: 1px solid $border; }
    QFrame#TopBar { border-bottom: 1px solid $border; }
    QFrame#Card { background: $surface; border: 1px solid $border; border-radius: 15px; }
    QFrame#VoiceCard { background: $surface; border: 1px solid $border; border-radius: 17px; }
    QFrame#Notice { background: $raised; border: 1px solid $border; border-radius: 11px; }
    QLabel#Brand, QLabel#Section { font-size: 17px; font-weight: 600; }
    QLabel#Heading { font-size: 28px; font-weight: 650; }
    QLabel#VoiceTitle { font-size: 29px; font-weight: 650; }
    QLabel#Metric { font-size: 23px; font-weight: 650; }
    QLabel#Caption, QLabel#NavGroup { color: $muted; font-size: 13px; }
    QLabel#NavGroup { font-weight: 600; }
    QLabel#Badge { font-size: 12px; font-weight: 600; }
    QLabel#Status { background: $active; color: $accent; padding: 6px 10px; border-radius: 8px; font-weight: 600; }
    QLabel#Warning { color: $attention; }
    QPushButton, QComboBox, QLineEdit { background: $raised; border: 1px solid $border; border-radius: 8px; padding: 8px 12px; min-height: 19px; }
    QPushButton { font-weight: 600; }
    QPushButton:hover, QComboBox:hover { background: $active; }
    QPushButton:pressed { background: $quiet; padding-top: 9px; padding-bottom: 7px; }
    QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: $accent; }
    QPushButton:disabled { color: $muted; background: $surface; }
    QPushButton#Primary { background: $action; color: $on_action; border-color: $action; }
    QPushButton#Primary:hover { border-color: $ink; }
    QPushButton#Primary:disabled { background: $quiet; color: $muted; border-color: $border; }
    QPushButton#Navigation { background: transparent; text-align: left; border-color: transparent; font-weight: 500; padding: 9px 11px; }
    QPushButton#Navigation:hover, QPushButton#Navigation:checked { background: $active; color: $accent; }
    QPushButton#Navigation:focus { border-color: $accent; }
    QListWidget, QPlainTextEdit, QTableWidget { background: $surface; border: 1px solid $border; border-radius: 9px; padding: 4px; }
    QListWidget::item { padding: 9px 6px; border-radius: 6px; }
    QListWidget::item:selected { background: $active; color: $ink; }
    QListWidget#EventList { background: transparent; border: none; outline: none; padding: 0px; }
    QListWidget#EventList::item { padding: 0px; }
    QTableWidget { alternate-background-color: $raised; gridline-color: $border; }
    QHeaderView::section { background: $raised; color: $muted; font-weight: 600; padding: 7px; border: none; }
    QComboBox QAbstractItemView { color: $ink; background: $surface; selection-background-color: $active; selection-color: $ink; }
    QScrollArea { background: transparent; border: 0; }
    QScrollArea#Paper { background: $quiet; border-radius: 12px; }
    QWidget#PaperStage { background: $quiet; }
    QMenu { background: $surface; color: $ink; border: 1px solid $border; padding: 4px; }
    QMenu::item { padding: 8px 18px; }
    QMenu::item:selected { background: $active; color: $ink; }
    QTabBar::tab { color: $muted; padding: 10px 14px; border-bottom: 2px solid transparent; }
    QTabBar::tab:selected { color: $accent; border-bottom-color: $accent; }
    QTabBar::tab:disabled { color: $muted; }
    QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
    QScrollBar::handle:vertical { background: $border; border-radius: 3px; min-height: 28px; }
    QScrollBar::add-page, QScrollBar::sub-page, QScrollBar::add-line, QScrollBar::sub-line { background: transparent; border: none; height: 0px; }
    QToolTip { color: $ink; background: $raised; border: 1px solid $border; }
    """).substitute(theme)


@lru_cache(maxsize=256)
def icon(name: str, color: str, size: int = 19) -> QIcon:
    svg = (ICON_ROOT / f"{name}.svg").read_bytes().replace(b"currentColor", color.encode("ascii"))
    renderer = QSvgRenderer(svg)
    result = QIcon()
    for ratio in (1, 2, 3):
        pixmap = QPixmap(size * ratio, size * ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        renderer.render(painter)
        painter.end()
        pixmap.setDevicePixelRatio(ratio)
        result.addPixmap(pixmap)
    return result


def label(text: str, role: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(role)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


def card(role: str = "Card") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName(role)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(7)
    return frame, layout


def translucent(color: str, opacity: int) -> QColor:
    result = QColor(color)
    result.setAlpha(opacity)
    return result


class VoiceWave(QWidget):
    """Recent audio levels, with movement driven by live input or output only."""

    def __init__(self):
        super().__init__()
        self.theme = THEMES["Dark"]
        self.tone = "accent"
        self.mode = "idle"
        self.levels = deque([0.0] * 43, maxlen=43)
        self.samples = list(self.levels)
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.advance)
        self.reduced = False
        self.setMinimumSize(180, 104)
        self.setAccessibleName("Microphone and speaker audio activity")

    def configure(self, theme: dict, reduced: bool) -> None:
        self.theme = theme
        self.reduced = reduced
        if reduced:
            self.timer.stop()
            self.samples = list(self.levels)
        self.update()

    def set_mode(self, mode: str, tone: str) -> None:
        if self.mode != mode:
            self.levels = deque([0.0] * self.levels.maxlen, maxlen=self.levels.maxlen)
            self.samples = list(self.levels)
            self.timer.stop()
        self.mode, self.tone = mode, tone
        self.update()

    def set_level(self, level: int, channel: str) -> None:
        if self.mode != channel or not self.isVisible():
            return
        self.levels.append(math.sqrt(max(0, min(level, 100)) / 100))
        if self.reduced:
            self.samples = list(self.levels)
            self.update()
        elif not self.timer.isActive():
            self.timer.start()

    def advance(self) -> None:
        if not self.isVisible():
            self.timer.stop()
            return
        difference = 0
        for i, target in enumerate(self.levels):
            delta = target - self.samples[i]
            self.samples[i] += delta * .27
            difference = max(difference, abs(delta))
        self.update()
        if difference < .012:
            self.timer.stop()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect()).adjusted(9, 10, -9, -10)
        middle = area.center().y()
        hue = self.theme[self.tone]
        painter.setPen(QPen(QColor(self.theme["border"]), 1))
        for height in (.2, .5, .8):
            y = area.top() + area.height() * height
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        gap = area.width() / len(self.samples)
        bars = QPen()
        bars.setWidthF(min(4, gap * .54))
        bars.setCapStyle(Qt.PenCapStyle.RoundCap)
        for i, amplitude in enumerate(self.samples):
            horizontal = area.left() + (i + .5) * gap
            height = 3 + amplitude * (area.height() * .75)
            opacity = min(255, int(98 + 98 * (i / len(self.samples)) + 90 * amplitude))
            bars.setColor(translucent(hue, opacity))
            painter.setPen(bars)
            painter.drawLine(QPointF(horizontal, middle - height / 2), QPointF(horizontal, middle + height / 2))


class EventDelegate(QStyledItemDelegate):
    def __init__(self, parent, compact: bool):
        super().__init__(parent)
        self.theme = THEMES["Dark"]
        self.compact = compact

    def sizeHint(self, option, index) -> QSize:
        return QSize(240, 69 if self.compact else 79)

    def paint(self, painter, option, index) -> None:
        row = index.data(Qt.ItemDataRole.UserRole)
        colors = self.theme
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(1, 2, -4, -5)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if not self.compact:
            painter.setPen(QPen(QColor(colors["border"]), 1))
            painter.drawLine(QPointF(rect.left() + 9, rect.top() - 4), QPointF(rect.left() + 9, rect.bottom() + 6))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors[row["tone"]]))
            painter.drawEllipse(QPointF(rect.left() + 9, rect.center().y()), 4, 4)
            rect.adjust(23, 0, 0, 0)
        painter.setPen(QPen(QColor(colors["accent" if selected else "border"]), 1))
        painter.setBrush(QColor(colors["active" if selected else "surface"]))
        painter.drawRoundedRect(rect, 10, 10)
        left = rect.left() + 12
        top = rect.top() + 8
        if not self.compact:
            icon(row["icon"], colors[row["tone"]], 17).paint(painter, int(left), int(top + 2), 17, 17)
            left += 26
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(colors["muted"]))
        title = row["kind"] + ("   /   " + row["time"] if row["time"] else "")
        state = row["status"]
        state_width = painter.fontMetrics().horizontalAdvance(state) + 16
        badge = QRectF(rect.right() - state_width - 10, top, state_width, 21)
        painter.setBrush(translucent(colors[row["tone"]], 28))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(badge, 6, 6)
        painter.setPen(QColor(colors[row["tone"]]))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, state)
        painter.setPen(QColor(colors["muted"]))
        line = float(max(0, badge.left() - left - 6))
        painter.drawText(QRectF(left, top, line, 21), Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, int(line)))
        font.setPixelSize(15)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(colors["ink"]))
        width = max(1, int(rect.right() - left - 12))
        painter.drawText(QRectF(left, top + 23, width, 23), Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(row["summary"], Qt.TextElideMode.ElideRight, width))
        painter.restore()


class EventList(QListWidget):
    def __init__(self, *, compact: bool = False):
        super().__init__()
        self.setObjectName("EventList")
        self.renderer = EventDelegate(self, compact)
        self.setItemDelegate(self.renderer)
        self.setUniformItemSizes(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rows = None

    def set_theme(self, theme: dict) -> None:
        self.renderer.theme = theme
        self.viewport().update()

    def set_rows(self, rows: list[dict]) -> None:
        if rows == self.rows:
            return
        self.rows = rows
        selected = self.currentItem()
        current_id = selected.data(Qt.ItemDataRole.UserRole)["id"] if selected else None
        scroll = self.verticalScrollBar().value()
        self.blockSignals(True)
        self.clear()
        for row in rows:
            item = QListWidgetItem(f"{row['kind']} · {row['status']} · {row['summary']}")
            item.setData(Qt.ItemDataRole.UserRole, row)
            item.setToolTip(row["summary"])
            self.addItem(item)
            if row["id"] == current_id:
                self.setCurrentItem(item)
        self.blockSignals(False)
        self.verticalScrollBar().setValue(scroll)
