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
    "Clinical Navy": dict(
        window="#f4f7fb", rail="#ffffff", surface="#ffffff", raised="#edf3fa", border="#e1e8f2",
        ink="#0b1e3b", muted="#64748b", accent="#0b1e3b", action="#0b1e3b", on_action="#ffffff",
        hover_action="#15325e", disabled_action="#94a3b8", active="#e8f0fc", positive="#1d4ed8", attention="#b45309",
        danger="#be123c", processing="#2563eb", speaking="#4338ca", quiet="#e6edf6",
        shadow="#d5dfec", hero="#0b1e3b", hero_ink="#ffffff", hero_muted="#a9bdd8",
    ),
    "Light": dict(
        window="#f1f5f9", rail="#ffffff", surface="#ffffff", raised="#eef4fc", border="#d8e2ef",
        ink="#0f172a", muted="#475569", accent="#1d4ed8", action="#1d4ed8", on_action="#ffffff",
        hover_action="#1e40af", disabled_action="#94a3b8", active="#e0ecff", positive="#1d4ed8", attention="#9a5b13",
        danger="#be123c", processing="#2563eb", speaking="#4338ca", quiet="#e2e8f0",
        shadow="#cbd5e1", hero="#0f172a", hero_ink="#ffffff", hero_muted="#b6c6dc",
    ),
    "Dark": dict(
        window="#0f172a", rail="#0b1220", surface="#162033", raised="#1c2940", border="#2b3a55",
        ink="#f1f5f9", muted="#94a3b8", accent="#7dd3fc", action="#93c5fd", on_action="#0b1e3b",
        hover_action="#bae6fd", disabled_action="#334155", active="#1e3a5f", positive="#60a5fa", attention="#f59e0b",
        danger="#fb7185", processing="#818cf8", speaking="#c4b5fd", quiet="#24324a",
        shadow="#070c16", hero="#1e293b", hero_ink="#f1f5f9", hero_muted="#94a3b8",
    ),
}
ICON_ROOT = Path(__file__).resolve().parents[1] / "assets" / "ui" / "lucide"


def stylesheet(theme: dict) -> str:
    return Template("""
    QMainWindow, QWidget#Workspace, QDialog#EntryEditor { background: $window; }
    QWidget { color: $ink; font-family: 'Segoe UI Variable Text', 'Inter', 'Plus Jakarta Sans', 'Segoe UI'; font-size: 10.5pt; }
    QFrame#Sidebar { background: $rail; border-right: 1px solid $border; }
    QFrame#TopBar { border-bottom: 1px solid $border; }
    QFrame#Card { background: $surface; border: 1px solid $border; border-radius: 18px; }
    QFrame#VoiceCard { background: $surface; border: 1px solid $border; border-radius: 20px; }
    QFrame#VitalTile { background: $raised; border: 1px solid $border; border-radius: 16px; }
    QFrame#Notice { background: $raised; border: 1px solid $border; border-radius: 14px; }
    QFrame#HeroNotice { background: $hero; border: 1px solid $hero; border-radius: 16px; }
    QFrame#HeroNotice QLabel { color: $hero_ink; }
    QFrame#HeroNotice QLabel#Caption { color: $hero_muted; font-size: 9pt; }
    QLabel#Brand, QLabel#Section { font-family: 'Segoe UI Variable Display', 'Segoe UI Variable Text', 'Segoe UI'; font-size: 12pt; font-weight: 700; }
    QLabel#Brand { font-size: 13pt; }
    QLabel#BrandBadge { background: $action; border-radius: 10px; }
    QLabel#Heading { font-family: 'Segoe UI Variable Display', 'Segoe UI Variable Text', 'Segoe UI'; font-size: 19.5pt; font-weight: 700; }
    QLabel#VoiceTitle { font-family: 'Segoe UI Variable Display', 'Segoe UI Variable Text', 'Segoe UI'; font-size: 21pt; font-weight: 700; }
    QLabel#Metric { font-family: 'Segoe UI Variable Display', 'Segoe UI Variable Text', 'Segoe UI'; font-size: 18pt; font-weight: 700; }
    QLabel#Caption, QLabel#NavGroup { color: $muted; font-size: 9.5pt; }
    QLabel#NavGroup { font-weight: 600; font-size: 9pt; }
    QLabel#Badge { font-size: 9pt; font-weight: 700; }
    QLabel#Status { background: $active; color: $accent; padding: 7px 13px; border-radius: 12px; font-weight: 600; font-size: 9.5pt; }
    QLabel#Warning { color: $attention; font-weight: 600; }
    QPushButton, QComboBox, QLineEdit { background: $surface; border: 1px solid $border; border-radius: 13px; padding: 8px 14px; min-height: 20px; }
    QComboBox { padding-right: 30px; }
    QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right; width: 28px; border: none; background: transparent; }
    QPushButton { background: $raised; font-weight: 600; }
    QPushButton:hover, QComboBox:hover { background: $active; border-color: $accent; }
    QPushButton:pressed { background: $quiet; padding-top: 9px; padding-bottom: 7px; }
    QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: $accent; }
    QPushButton:disabled { color: $muted; background: $surface; border-color: $border; }
    QPushButton#Primary { background: $action; color: $on_action; border-color: $action; border-radius: 14px; padding: 9px 16px; }
    QPushButton#Primary:hover { background: $hover_action; border-color: $hover_action; }
    QPushButton#Primary:disabled { background: $disabled_action; color: $on_action; border-color: $disabled_action; }
    QPushButton#Navigation { background: transparent; color: $muted; text-align: left; border-color: transparent; border-radius: 13px; font-weight: 600; padding: 10px 13px; }
    QPushButton#Navigation:hover { background: $active; color: $ink; }
    QPushButton#Navigation:checked { background: $action; color: $on_action; border-color: $action; }
    QPushButton#Navigation:focus { outline: none; }
    QListWidget, QPlainTextEdit, QTableWidget { background: $surface; border: 1px solid $border; border-radius: 14px; padding: 6px; }
    QListWidget::item { padding: 9px 8px; border-radius: 9px; }
    QListWidget::item:selected { background: $active; color: $ink; }
    QListWidget#EventList { background: transparent; border: none; outline: none; padding: 0px; }
    QListWidget#EventList::item { padding: 0px; }
    QTableWidget { alternate-background-color: $raised; gridline-color: $border; }
    QHeaderView::section { background: $raised; color: $muted; font-weight: 600; padding: 8px; border: none; }
    QComboBox QAbstractItemView { color: $ink; background: $surface; selection-background-color: $active; selection-color: $ink; border-radius: 10px; }
    QScrollArea { background: transparent; border: 0; }
    QScrollArea#Paper { background: $quiet; border-radius: 16px; }
    QWidget#PaperStage { background: $quiet; }
    QMenu { background: $surface; color: $ink; border: 1px solid $border; border-radius: 12px; padding: 5px; }
    QMenu::item { padding: 8px 18px; border-radius: 8px; }
    QMenu::item:selected { background: $active; color: $ink; }
    QTabBar::tab { color: $muted; padding: 10px 14px; border-bottom: 2px solid transparent; font-weight: 600; }
    QTabBar::tab:selected { color: $accent; border-bottom-color: $accent; }
    QTabBar::tab:disabled { color: $muted; }
    QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
    QScrollBar::handle:vertical { background: $border; border-radius: 4px; min-height: 28px; }
    QScrollBar::add-page, QScrollBar::sub-page, QScrollBar::add-line, QScrollBar::sub-line { background: transparent; border: none; height: 0px; }
    QToolTip { color: $ink; background: $surface; border: 1px solid $border; }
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
        self.theme = THEMES["Clinical Navy"]
        self.tone = "accent"
        self.mode = "idle"
        self.levels = deque([0.0] * 43, maxlen=43)
        self.samples = list(self.levels)
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.advance)
        self.reduced = False
        self.setMinimumSize(180, 86)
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
        self.theme = THEMES["Clinical Navy"]
        self.compact = compact

    def sizeHint(self, option, index) -> QSize:
        return QSize(240, 64 if self.compact else 76)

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
        painter.setBrush(QColor(colors["raised" if selected else "surface"]))
        painter.drawRoundedRect(rect, 14, 14)
        left = rect.left() + 12
        top = rect.top() + 8
        if not self.compact:
            icon(row["icon"], colors[row["tone"]], 17).paint(painter, int(left), int(top + 2), 17, 17)
            left += 26
        font = QFont(option.font)
        font.setPointSizeF(9.0)
        painter.setFont(font)
        painter.setPen(QColor(colors["muted"]))
        title = row["kind"] + ("   /   " + row["time"] if row["time"] else "")
        state = row["status"]
        state_width = painter.fontMetrics().horizontalAdvance(state) + 18
        badge = QRectF(rect.right() - state_width - 10, top, state_width, 22)
        painter.setBrush(translucent(colors[row["tone"]], 30))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(badge, 9, 9)
        painter.setPen(QColor(colors[row["tone"]]))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, state)
        painter.setPen(QColor(colors["muted"]))
        line = float(max(0, badge.left() - left - 6))
        painter.drawText(QRectF(left, top, line, 21), Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, int(line)))
        font.setPointSizeF(11.0)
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
