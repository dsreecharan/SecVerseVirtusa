from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout

from app.encounters import Encounters, ManualEdit, ManualPreview, describe
from app.reporting import clinical_clock
from app.ui_components import label


class EntryEditor(QDialog):
    review_requested = Signal(object)
    save_requested = Signal(object)

    def __init__(self, record: dict, entry: dict, parent):
        super().__init__(parent)
        self.setWindowTitle("Edit clinical entry")
        self.setObjectName("EntryEditor")
        self.resize(570, 470)
        self.encounter_id = record["id"]
        self.entry_id = entry["id"]
        self.request = None
        self.reviewed = None
        self.saving = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(label("Edit clinical entry", "Heading"))
        layout.addWidget(label(f"{record['patient']['id']}  ·  {entry['label']}  ·  v{entry['version']}", "Caption"))
        layout.addWidget(label("Corrected statement", "Section"))
        self.statement = QPlainTextEdit(entry["text"])
        self.statement.setAccessibleName("Corrected statement")
        self.statement.setTabChangesFocus(True)
        layout.addWidget(self.statement, 2)
        form = QFormLayout()
        self.medication_name = QLineEdit()
        self.medication_name.setMaxLength(80)
        self.medication_name.setPlaceholderText("Optional, type the correct name")
        if Encounters.can_correct_medication(entry, typed=True):
            form.addRow("Corrected medication name", self.medication_name)
        else:
            self.medication_name.hide()
        self.clock = QLineEdit()
        self.clock.setMaxLength(5)
        self.clock.setPlaceholderText("Optional, HH:MM")
        form.addRow("Override clinical time", self.clock)
        layout.addLayout(form)
        layout.addWidget(label("Review the updated wording and clinical details before saving.", "Caption"))
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("Correction preview")
        self.preview.setPlaceholderText("Your correction preview will appear here.")
        layout.addWidget(self.preview, 1)
        self.feedback = label("", "Warning")
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.cancel_button = self.buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = QPushButton("Review edit")
        self.review_button.setDefault(True)
        self.save_button = QPushButton("Apply edit")
        self.save_button.setObjectName("Primary")
        self.save_button.setAutoDefault(False)
        self.buttons.addButton(self.review_button, QDialogButtonBox.ButtonRole.ActionRole)
        self.buttons.addButton(self.save_button, QDialogButtonBox.ButtonRole.ActionRole)
        self.buttons.rejected.connect(self.reject)
        self.review_button.clicked.connect(self.review)
        self.save_button.clicked.connect(self.save)
        layout.addWidget(self.buttons)
        self.statement.textChanged.connect(self.clear_review)
        self.clock.textChanged.connect(self.clear_review)
        self.medication_name.textChanged.connect(self.clear_review)
        self.save_button.setEnabled(False)

    def clear_review(self) -> None:
        self.reviewed = None
        self.request = None
        self.preview.clear()
        self.feedback.hide()
        self.save_button.setEnabled(False)

    def set_busy(self, busy: bool) -> None:
        self.review_button.setEnabled(not busy)
        self.statement.setReadOnly(busy)
        self.clock.setReadOnly(busy)
        self.medication_name.setReadOnly(busy)
        self.cancel_button.setEnabled(not self.saving)
        self.save_button.setEnabled(not busy and self.reviewed is not None)

    def review(self) -> None:
        self.clear_review()
        self.request = ManualEdit(self.encounter_id, self.entry_id, self.statement.toPlainText(),
                                  self.clock.text(), self.medication_name.text())
        self.set_busy(True)
        self.review_requested.emit(self.request)

    def show_review(self, reviewed: ManualPreview) -> None:
        if self.request != reviewed.edit:
            return
        self.reviewed = reviewed
        entry = reviewed.entry
        detail = [describe(entry), f"Type  ·  {entry['kind'].capitalize()}",
                  f"Clinical time  ·  {clinical_clock(entry, local=True)}"]
        if entry["verification"] == "confirmed":
            detail.append("Saves as a reviewed correction.")
        else:
            detail.append("Saves as an entry awaiting confirmation.")
        self.preview.setPlainText("\n".join(detail))
        self.save_button.setText("Apply reviewed edit" if entry["verification"] == "confirmed" else "Save pending edit")
        self.set_busy(False)

    def save(self) -> None:
        if self.reviewed is not None:
            self.saving = True
            self.set_busy(True)
            self.save_requested.emit(self.reviewed)

    def show_error(self, edit: ManualEdit, message: str) -> None:
        if self.request == edit:
            self.saving = False
            self.reviewed = None
            self.feedback.setText(message)
            self.feedback.show()
            self.set_busy(False)

    def reject(self) -> None:
        if not self.saving:
            super().reject()
