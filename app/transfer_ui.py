from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFormLayout, QHBoxLayout, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from app.handover_transfer import (
    FACILITIES, Outbox, RelayClient, auto_deliver_handover, local_ambulance_tokens, local_hospital_tokens,
)
from app.storage import Store
from app.ui_components import card, label


class TransferPanel(QWidget):
    transfer_finished = Signal(str, object, str)

    STATES = {
        "queued": "Queued on this workstation",
        "awaiting_request": "Waiting for the hospital to request the handover",
        "consent_requested": "Waiting for hospital consent approval",
        "available": "Available to the assigned hospital",
        "retrieved": "Retrieved by the hospital · awaiting acknowledgment",
        "accepted": "Acknowledged by the hospital",
        "needs_review": "Queue the updated reviewed handover",
    }

    def __init__(self, parent, data: Path, configuration: tuple[str, str]):
        super().__init__(parent)
        self.data = data
        self.client = RelayClient(*configuration)
        self.inbox_url = QUrl(self.client.url + "/")
        self.hospital_tokens = local_hospital_tokens(configuration)
        self.ambulance_tokens = local_ambulance_tokens(configuration)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="handover")
        self.future = None
        self.pending_operation = None
        self.dispatch_hospital_name = ""
        self.rows = {}
        self.preferred = None
        self.confirming = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        transfer, transfer_layout = card()
        transfer_layout.addWidget(label("Transfer a reviewed handover", "Section"))
        self.dispatch_banner = label("", "Caption")
        self.dispatch_banner.hide()
        transfer_layout.addWidget(self.dispatch_banner)
        fields = QFormLayout()
        fields.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.encounter = QComboBox()
        self.encounter.setAccessibleName("Closed EMS encounter")
        self.encounter.currentIndexChanged.connect(self.select_record)
        fields.addRow("Encounter", self.encounter)
        self.facility = QComboBox()
        self.facility.setAccessibleName("Destination hospital")
        self.facility.setPlaceholderText("Choose the receiving hospital")
        for code, (name, mode) in FACILITIES.items():
            self.facility.addItem(f"{name} · {mode.upper()}", code)
        self.facility.setCurrentIndex(-1)
        fields.addRow("Destination", self.facility)
        transfer_layout.addLayout(fields)
        controls = QHBoxLayout()
        self.auto_deliver_btn = self.button("1-click send & deliver", self.send_and_deliver)
        self.auto_deliver_btn.setObjectName("Primary")
        self.queue = self.button("Queue transfer", self.queue_transfer)
        self.approve = self.button("Approve consent release", self.approve_request)
        self.sync = self.button("Sync now", self.start)
        for button in (self.auto_deliver_btn, self.queue, self.approve, self.sync):
            controls.addWidget(button)
        controls.addStretch()
        transfer_layout.addLayout(controls)
        layout.addWidget(transfer)

        progress, progress_layout = card()
        progress_layout.addWidget(label("Transfer status", "Section"))
        self.assignment = label("", "Caption")
        progress_layout.addWidget(self.assignment)
        self.status = label("Loading saved encounters…")
        progress_layout.addWidget(self.status)
        self.feedback = label("", "Warning")
        self.feedback.hide()
        progress_layout.addWidget(self.feedback)
        layout.addWidget(progress)
        layout.addWidget(self.build_inbox())
        layout.addStretch()
        self.facility.currentIndexChanged.connect(self.render)

        self.poller = QTimer(self)
        self.poller.timeout.connect(self.finish_job)
        self.retry = QTimer(self)
        self.retry.timeout.connect(self.start)
        self.retry.start(5000)
        self.render()

    @staticmethod
    def button(text, callback):
        button = QPushButton(text)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        return button

    def build_inbox(self):
        inbox, layout = card()
        heading = QHBoxLayout()
        heading.addWidget(label("Separate Role Web Apps (Open in Own Browser Tabs)", "Section"), 1)
        self.open_operator_button = self.button("Open Operator Web App", lambda: self.open_portal("operator"))
        self.open_hospital_button = self.button("Open Hospital Web App", lambda: self.open_portal("hospital"))
        self.open_inbox_button = self.button("Open Role Launcher", self.open_inbox)
        heading.addWidget(self.open_operator_button)
        heading.addWidget(self.open_hospital_button)
        heading.addWidget(self.open_inbox_button)
        layout.addLayout(heading)
        if self.hospital_tokens or self.ambulance_tokens:
            layout.addWidget(label("Copy a role access token below to sign into the corresponding RBAC view. Sign out before switching roles.",
                                   "Caption"))
            op_row = QHBoxLayout()
            op_row.addWidget(label("112 Operator Dispatch & Transfer Control · OPERATOR"), 1)
            self.copy_operator_token_btn = self.button("Copy Operator token", self.copy_operator_token)
            op_row.addWidget(self.copy_operator_token_btn)
            layout.addLayout(op_row)
            if self.ambulance_tokens:
                amb_row = QHBoxLayout()
                amb_row.addWidget(label("In-Vehicle Ambulance Navigation MDT · AMBULANCE"), 1)
                self.ambulance_unit_combo = QComboBox()
                for unit_id in self.ambulance_tokens:
                    self.ambulance_unit_combo.addItem(unit_id, unit_id)
                amb_row.addWidget(self.ambulance_unit_combo)
                self.copy_ambulance_token_btn = self.button("Copy Ambulance token", self.copy_ambulance_token)
                amb_row.addWidget(self.copy_ambulance_token_btn)
                layout.addLayout(amb_row)
        else:
            layout.addWidget(label("Sign in with the access token issued for the receiving hospital, ambulance MDT, or operator.", "Caption"))
        self.copy_token_buttons = {}
        for facility, (name, mode) in FACILITIES.items():
            if facility not in self.hospital_tokens:
                continue
            row = QHBoxLayout()
            row.addWidget(label(f"{name} · {mode.upper()}"), 1)
            button = self.button(f"Copy {name.removeprefix('Demo ')} token",
                                 lambda _checked=False, facility=facility: self.copy_token(facility))
            self.copy_token_buttons[facility] = button
            row.addWidget(button)
            layout.addLayout(row)
        self.inbox_feedback = label("", "Caption")
        self.inbox_feedback.hide()
        layout.addWidget(self.inbox_feedback)
        return inbox

    def open_inbox(self):
        if not QDesktopServices.openUrl(self.inbox_url):
            self.inbox_feedback.setText(f"Open {self.inbox_url.toDisplayString()} in your browser.")
            self.inbox_feedback.show()

    def open_portal(self, portal: str):
        tok = self.client.token if portal == "operator" else self.hospital_tokens.get("demo-fhir", "")
        if tok:
            QApplication.clipboard().setText(tok)
        target = QUrl(self.client.url.rstrip("/") + f"/{portal}")
        if not QDesktopServices.openUrl(target):
            self.inbox_feedback.setText(f"Open {target.toDisplayString()} in your browser.")
            self.inbox_feedback.show()
        else:
            self.inbox_feedback.setText(f"Opened /{portal} web app and copied {portal} token.")
            self.inbox_feedback.show()

    def copy_operator_token(self):
        QApplication.clipboard().setText(self.client.token)
        self.inbox_feedback.setText("112 Operator RBAC token copied.")
        self.inbox_feedback.show()

    def copy_ambulance_token(self):
        unit_id = self.ambulance_unit_combo.currentData()
        if unit_id and unit_id in self.ambulance_tokens:
            QApplication.clipboard().setText(self.ambulance_tokens[unit_id])
            self.inbox_feedback.setText(f"Ambulance MDT token for {unit_id} copied.")
            self.inbox_feedback.show()

    def copy_token(self, facility: str):
        QApplication.clipboard().setText(self.hospital_tokens[facility])
        self.inbox_feedback.setText(f"{FACILITIES[facility][0]} token copied.")
        self.inbox_feedback.show()

    def focus_encounter(self, encounter: str | None):
        self.preferred = encounter
        self.start()

    def set_dispatch_destination(self, dispatch_hospital: str, facility_code: str) -> None:
        if facility_code not in FACILITIES:
            return
        self.dispatch_hospital_name = dispatch_hospital
        name, mode = FACILITIES[facility_code]
        self.dispatch_banner.setText(
            f"Linked from 112 Dispatch: {dispatch_hospital}  →  {name} ({mode.upper()})"
        )
        self.dispatch_banner.show()
        encounter = self.encounter.currentData()
        if self.future is None and not self.rows.get(encounter):
            target_idx = self.facility.findData(facility_code)
            if target_idx >= 0 and self.facility.currentIndex() != target_idx:
                with QSignalBlocker(self.facility):
                    self.facility.setCurrentIndex(target_idx)
                self.render()

    def send_and_deliver(
        self,
        _checked=False,
        *,
        encounter_id: str | None = None,
        facility_code: str | None = None,
    ) -> None:
        encounter = encounter_id or self.encounter.currentData()
        facility = facility_code or self.facility.currentData()
        if not encounter or facility not in FACILITIES:
            return
        self.preferred = encounter
        operation = ("auto_deliver", encounter, facility)
        if self.future is not None or self.confirming:
            self.pending_operation = operation
            return
        self.start(operation=operation)

    def start(self, _checked=False, *, operation=None):
        if self.future is not None or self.confirming:
            if operation:
                self.pending_operation = operation
            return
        if operation:
            self.show_feedback("")
        target_id = operation[1] if operation else ""
        self.future = self.executor.submit(self.run_job, operation)
        self._last_op_encounter = target_id
        self.poller.start(100)
        self.render()

    def run_job(self, operation):
        outbox = Outbox(self.data)
        error = ""
        if operation:
            action, encounter, value = operation
            try:
                if action == "queue":
                    outbox.queue(encounter, value)
                elif action == "auto_deliver":
                    auto_deliver_handover(outbox, self.client, encounter, value, self.hospital_tokens)
                else:
                    outbox.approve(self.client, encounter, value)
            except (KeyError, ValueError, OSError, RuntimeError) as problem:
                error = str(problem)
        if not operation or operation[0] != "auto_deliver" or error:
            outbox.sync(self.client)
        records = [record for record in Store(self.data).records()
                   if record["status"] == "closed" and record["patient"].get("synthetic")]
        return records, outbox.rows(), error

    def finish_job(self):
        if not self.future.done():
            return
        self.poller.stop()
        future, self.future = self.future, None
        target_id = getattr(self, "_last_op_encounter", "")
        try:
            records, rows, error = future.result()
        except Exception as problem:
            self.show_feedback(f"Transfer workspace unavailable. {problem}")
            self.render()
            self.transfer_finished.emit(target_id, None, str(problem))
            return
        self.rows = {row["encounter"]: row for row in rows}
        previous = self.encounter.currentData()
        preferred = self.preferred or previous
        self.preferred = None
        choices = [(f"{record['patient']['id']}  ·  {record['id'][:8]}", record["id"]) for record in records]
        current = [(self.encounter.itemText(i), self.encounter.itemData(i)) for i in range(self.encounter.count())]
        if current != choices:
            self.encounter.blockSignals(True)
            self.encounter.clear()
            for title, encounter in choices:
                self.encounter.addItem(title, encounter)
            self.encounter.blockSignals(False)
        index = max(0, self.encounter.findData(preferred))
        if self.encounter.currentIndex() != index:
            self.encounter.setCurrentIndex(index)
        elif self.encounter.currentData() != previous:
            self.select_record()
        if error:
            self.show_feedback(error)
        self.render()
        emitted_row = self.rows.get(target_id or self.encounter.currentData())
        self.transfer_finished.emit(target_id or (self.encounter.currentData() or ""), emitted_row, error)
        if self.pending_operation is not None:
            queued_op, self.pending_operation = self.pending_operation, None
            self.start(operation=queued_op)

    def select_record(self):
        self.facility.setCurrentIndex(-1)
        self.show_feedback("")
        self.render()

    def show_feedback(self, message: str):
        self.feedback.setText(message)
        self.feedback.setVisible(bool(message))

    def render(self):
        encounter = self.encounter.currentData()
        row = self.rows.get(encounter)
        idle = self.future is None
        if row:
            with QSignalBlocker(self.facility):
                self.facility.setCurrentIndex(self.facility.findData(row["facility"]))
        self.facility.setEnabled(idle and bool(encounter) and row is None)
        can_send = idle and bool(encounter) and bool(self.facility.currentData())
        self.auto_deliver_btn.setEnabled(can_send)
        self.queue.setEnabled(can_send)
        self.sync.setEnabled(idle)
        self.queue.setText("Queue update" if row else "Queue transfer")
        needs_consent = bool(row and row["state"] == "consent_requested")
        self.approve.setVisible(needs_consent)
        self.approve.setEnabled(idle and needs_consent)
        self.assignment.setVisible(bool(row))
        if row:
            self.assignment.setText(f"{FACILITIES[row['facility']][0]}  ·  Handover version {row['version']}")
            details = f"\n{row['message']}" if row["message"] else ""
            self.status.setText(self.STATES[row["state"]] + details)
        elif encounter:
            self.status.setText("Ready to queue once all entries are reviewed.")
        elif idle:
            self.status.setText("Close and review an encounter to transfer its handover.")

    def queue_transfer(self):
        encounter, facility = self.encounter.currentData(), self.facility.currentData()
        if not encounter or facility not in FACILITIES or self.future is not None:
            return
        row = self.rows.get(encounter)
        title = "Queue reviewed handover"
        detail = f"Share the reviewed handover for {self.encounter.currentText()} with {FACILITIES[facility][0]}?"
        if row:
            title = "Queue reviewed update"
        else:
            detail += "\n\nThis encounter will use the same receiving hospital for future updates."
        if self.confirm(title, detail):
            self.start(operation=("queue", encounter, facility))

    def approve_request(self):
        encounter = self.encounter.currentData()
        row = self.rows.get(encounter)
        if row and self.confirm("Approve consent release",
                                f"Release this FHIR handover document to {FACILITIES[row['facility']][0]}?"):
            self.start(operation=("approve", encounter, row["version"]))

    def confirm(self, title: str, detail: str) -> bool:
        self.confirming = True
        try:
            return QMessageBox.question(self, title, detail) == QMessageBox.StandardButton.Yes
        finally:
            self.confirming = False

    def stop(self) -> bool:
        self.retry.stop()
        self.poller.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)
        return self.future is None or self.future.done()
