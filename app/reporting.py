from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from app.encounters import PENDING, describe
from app.storage import Store, utc_now

NAVY = colors.HexColor("#102132")
TEAL = colors.HexColor("#147B72")
GRAY = colors.HexColor("#576476")
AMBER = colors.HexColor("#904712")


@dataclass(frozen=True)
class Export:
    folder: Path
    status: str
    report_id: str


def report_status(record: dict) -> str:
    verified = any(event["verification"] == "confirmed" for event in record["events"])
    pending = any(event["verification"] in PENDING
                  or (event["verification"] == "confirmed" and event["assertion"] == "uncertain")
                  for event in record["events"])
    return "REVIEWED" if record["status"] == "closed" and verified and not pending else "DRAFT / UNRESOLVED"


def event_line(event: dict) -> str:
    time = event.get("clinical_time") or "Time unknown"
    if event.get("time_source") == "relative_to_stated_clock":
        time += " (relative)"
    if event["kind"] == "device":
        value = event["fields"]["value"]
        reading = f"{value} {event['fields']['unit']}" if value is not None else "unavailable, poor signal"
        return f"{time} | SIMULATED | {event['label']} {reading}"
    return f"{time} | {event['verification'].upper()} | {describe(event)}"


def vital_value(event: dict) -> str:
    fields = event["fields"]
    raw_time = event.get("clinical_time")
    if raw_time and "T" in raw_time:
        time = datetime.fromisoformat(raw_time).astimezone(timezone.utc).strftime("%H:%M:%S UTC")
    else:
        time = raw_time or "time unknown"
    value = f"{fields['value']} {fields['unit']}" if fields.get("value") is not None else "unavailable"
    return f"{value} ({time})"


def summary_pdf(path: Path, record: dict, status: str, report_id: str, generated_at: str) -> bool:
    page = Canvas(str(path), pagesize=A4)
    page.setTitle("Prehospital Clinical Handover Report")
    width, height = A4
    margin = 39
    usable = width - 2 * margin
    page.setFillColor(NAVY)
    page.rect(0, height - 109, width, 109, fill=1, stroke=0)
    page.setFillColor(colors.HexColor("#72DFCC"))
    page.setFont("Helvetica-Bold", 10)
    page.drawString(margin, height - 32, "SECVERSE   /   FIELD-TO-RECORD")
    page.setFillColor(colors.white)
    page.setFont("Helvetica-Bold", 19)
    page.drawString(margin, height - 61, "PREHOSPITAL CLINICAL HANDOVER REPORT")
    page.setFont("Helvetica", 11)
    page.drawString(margin, height - 85, f"SYNTHETIC PATIENT  |  {status}")

    normal = ParagraphStyle("Handover", fontName="Helvetica", fontSize=10, leading=14, textColor=NAVY,
                            splitLongWords=True)
    small = ParagraphStyle("Meta", parent=normal, fontSize=9, leading=12, textColor=GRAY)
    y = height - 130

    def write(text, style=normal):
        nonlocal y
        paragraph = Paragraph(escape(text), style)
        _, used = paragraph.wrap(usable, height)
        if y - used < 78:
            return False
        paragraph.drawOn(page, margin, y - used)
        y -= used + 5
        return True

    def heading(label):
        nonlocal y
        y -= 12
        page.setFillColor(TEAL)
        page.setFont("Helvetica-Bold", 10)
        page.drawString(margin, y, label.upper())
        y -= 8

    write(f"Patient {record['patient']['id']}   |   Encounter {record['id']}")
    closed = record["closed_at"] or "Open"
    write(f"Transport documentation opened {record['started_at']}  /  Closed {closed}", small)

    events = [event for event in record["events"] if event["verification"] not in {"rejected", "superseded"}]
    pending = [event for event in events if event["verification"] in PENDING]
    confirmed = [event for event in events if event["verification"] == "confirmed"]
    device = [event for event in events if event["kind"] == "device"]
    observations = [event for event in confirmed if event["kind"] in {"finding", "observation"}]
    overflow = False
    heading("Presenting condition and latest assessment")
    if observations:
        beginning = describe(observations[0])
        write("Initial  " + (beginning[:270] + "..." if len(beginning) > 270 else beginning))
        overflow = len(beginning) > 270
        if len(observations) > 1:
            latest = describe(observations[-1])
            write("Latest  " + (latest[:270] + "..." if len(latest) > 270 else latest))
            overflow |= len(latest) > 270
    else:
        write("No assessment has been verified.")
    heading("Verification and unresolved information")
    write(f"{len(confirmed)} verified   /   {len(pending)} awaiting review   /   {len(device)} simulated readings")
    unresolved = Counter(field.replace("_", " ") for event in pending for field in event["unresolved"])
    if unresolved:
        write("Missing fields  " + ", ".join(f"{field} ({count})" for field, count in sorted(unresolved.items())))
    if device or any(event["kind"] == "vital" for event in confirmed):
        heading("Initial and latest recorded measurements")
        spoken = [event for event in confirmed if event["kind"] == "vital"]
        for source, readings in (("Documented", spoken), ("SIMULATED", device)):
            labels = {}
            for event in readings:
                labels.setdefault(event["label"], []).append(event)
            for measurement, samples in labels.items():
                latest = f"  /  Latest {vital_value(samples[-1])}" if len(samples) > 1 else ""
                if not write(f"{source}  |  {measurement}  |  Initial {vital_value(samples[0])}{latest}", small):
                    overflow = True
    heading("Encounter timeline")
    shown = 0
    for event in (event for event in events if event["kind"] != "device"):
        if not write(event_line(event)):
            overflow = True
            break
        shown += 1
    if shown == 0 and not overflow:
        write("No dictated entries.")
    if len(device) > 2:
        overflow = True
    if overflow:
        page.setFillColor(AMBER)
        page.setFont("Helvetica-Bold", 10)
        page.drawString(margin, 62, "See the detailed supplement for the complete encounter timeline.")
    page.setStrokeColor(colors.HexColor("#C6D1D9"))
    page.line(margin, 50, width - margin, 50)
    page.setFillColor(GRAY)
    page.setFont("Helvetica", 8)
    page.drawString(margin, 35, f"Report {report_id}   |   Generated {generated_at}")
    page.drawRightString(width - margin, 21, "1 / 1")
    page.save()
    return overflow


def supplement_pdf(path: Path, record: dict) -> None:
    style = ParagraphStyle("Supplement", fontName="Helvetica", fontSize=10, leading=14, splitLongWords=True)
    header = ParagraphStyle("SupplementTitle", parent=style, fontName="Helvetica-Bold", fontSize=17, leading=22)
    content = [Paragraph("Detailed encounter record", header),
               Paragraph(escape(f"Synthetic patient {record['patient']['id']}"), style), Spacer(1, 12)]
    for event in record["events"]:
        content.extend((Paragraph(escape(event_line(event)), style), Spacer(1, 8)))
    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=42, rightMargin=42).build(content)


def fhir_lite(record: dict, export_id: str, timestamp: str) -> dict:
    identifier = record["id"]
    patient_url, encounter_url = f"Patient/{identifier}", f"Encounter/{identifier}"
    resources = [
        {"resourceType": "Patient", "id": identifier, "identifier": [{"value": record["patient"]["id"]}]},
        {"resourceType": "Encounter", "id": identifier, "subject": {"reference": patient_url},
         "status": "finished" if record["status"] == "closed" else "in-progress",
         "period": {"start": record["started_at"], **({"end": record["closed_at"]} if record["closed_at"] else {})}},
    ]
    for event in record["events"]:
        if event["verification"] != "confirmed":
            continue
        common = {"id": event["id"], "subject": {"reference": patient_url}}
        kind, assertion = event["kind"], event["assertion"]
        if kind == "procedure" and assertion == "completed":
            resource = {**common, "resourceType": "Procedure", "status": "completed",
                        "code": {"text": event["label"]}, "encounter": {"reference": encounter_url}}
        elif kind == "medication" and assertion == "completed":
            fields = event["fields"]
            resource = {**common, "resourceType": "MedicationAdministration", "status": "completed",
                        "context": {"reference": encounter_url}, "medicationCodeableConcept": {"text": event["label"]},
                        "_effectiveDateTime": {"extension": [
                            {"url": "http://hl7.org/fhir/StructureDefinition/data-absent-reason", "valueCode": "unknown"}]},
                        "dosage": {"route": {"text": fields["route"]},
                                   "dose": {"value": float(fields["dose"]), "unit": fields["dose_unit"]}}}
        elif kind in {"finding", "observation", "vital"} and assertion == "reported":
            resource = {**common, "resourceType": "Observation", "status": "final",
                        "code": {"text": event["label"]}, "encounter": {"reference": encounter_url},
                        "valueString": describe(event)}
        else:
            continue
        if event.get("clinical_time"):
            resource["note"] = [{"text": f"Stated time {event['clinical_time']} ({event['time_source']})."}]
        resources.append(resource)
    return {"resourceType": "Bundle", "id": export_id, "type": "collection", "timestamp": timestamp,
            "meta": {"tag": [{"code": "fhir-lite", "display": "FHIR-lite / not validated as FHIR R4"},
                             {"code": "synthetic", "display": "Synthetic patient"}]},
            "entry": [{"resource": resource} for resource in resources]}


def generate(store: Store, encounter_id: str, directory: Path) -> Export:
    report_id = str(uuid4())
    record = store.get(encounter_id)
    store.audit(encounter_id, expected_revision=record["revision"])
    record = store.save(record, "export_requested", {"report_id": report_id})
    audit = store.audit(encounter_id, expected_revision=record["revision"])
    generated_at, status = utc_now(), report_status(record)
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / report_id
    payload = {"schema_version": "1.0", "export_id": report_id, "generated_at": generated_at,
               "report_status": status, "encounter": record, "audit": audit}
    with TemporaryDirectory(prefix="export-", dir=directory) as temporary:
        staging = Path(temporary) / "handover"
        staging.mkdir()
        if summary_pdf(staging / "handover.pdf", record, status, report_id, generated_at):
            supplement_pdf(staging / "supplement.pdf", record)
        for name, content in (("encounter.json", payload), ("fhir-lite.json", fhir_lite(record, report_id, generated_at))):
            (staging / name).write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        files = [path.name for path in staging.iterdir()]
        staging.rename(final)
        try:
            store.save(record, "report_exported", {"report_id": report_id, "status": status, "files": files})
        except Exception:
            final.rename(staging)
            raise
    return Export(final, status, report_id)
