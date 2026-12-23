from __future__ import annotations

import hashlib
import json
import re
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
                  or (event["verification"] == "confirmed" and (event["assertion"] in {"uncertain", "unknown"}
                                                                  or event["unresolved"]))
                  for event in record["events"])
    return "REVIEWED" if record["status"] == "closed" and verified and not pending else "DRAFT / UNRESOLVED"


def clinical_clock(event: dict) -> str:
    time = event.get("clinical_time") or event.get("time_expression") or "Time unknown"
    if day := event.get("clinical_day_offset"):
        time += f" ({day:+d} day)"
    if event.get("time_source") == "relative_to_stated_clock":
        time += " (relative)"
    return time


def event_line(event: dict) -> str:
    time = clinical_clock(event)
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
    value = (f"{fields['value']} {fields.get('unit', '(unit unrecorded)')}"
             if fields.get("value") is not None else "unavailable")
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
    overflow = False

    def write(text, style=normal):
        nonlocal y, overflow
        paragraph = Paragraph(escape(text), style)
        _, used = paragraph.wrap(usable, height)
        if y - used < 78:
            overflow = True
            return False
        paragraph.drawOn(page, margin, y - used)
        y -= used + 5
        return True

    def heading(label):
        nonlocal y, overflow
        if y < 117:
            overflow = True
            return False
        y -= 12
        page.setFillColor(TEAL)
        page.setFont("Helvetica-Bold", 10)
        page.drawString(margin, y, label.upper())
        y -= 8
        return True

    patient = record["patient"]
    write(f"Patient {patient['id']}   |   Encounter {record['id']}")
    demographics = []
    if patient.get("name"):
        demographics.append(f"Reported name {patient['name']}")
    if patient.get("provisional_identifier"):
        demographics.append(f"Provisional ID {patient['provisional_identifier']}")
    if patient.get("age"):
        demographics.append(f"Reported age {patient['age']} years")
    if demographics:
        write("   /   ".join(demographics), small)
    closed = record["closed_at"] or "Open"
    write(f"Documentation opened {record['started_at']}  /  Closed {closed}", small)

    events = [event for event in record["events"] if event["verification"] not in {"rejected", "superseded"}]
    pending = [event for event in events if event["verification"] in PENDING]
    confirmed = [event for event in events if event["verification"] == "confirmed"]
    device = [event for event in events if event["kind"] == "device"]
    observations = [event for event in confirmed if event["kind"] in {"finding", "observation"}
                    and not event["fields"].get("category") and event["assertion"] != "historical"]
    background = (
        ("Incident", [item for item in confirmed if item["fields"].get("category") == "incident"]),
        ("Pickup", [item for item in confirmed if item["fields"].get("category") == "pickup"]),
        ("History", [item for item in confirmed if item["fields"].get("category") == "history"
                     or item["assertion"] == "historical"]),
        ("Allergies", [item for item in confirmed if item["fields"].get("category") == "allergies"]),
    )
    if any(items for _, items in background) and heading("Incident, history and allergies"):
        for title, items in background:
            if items:
                statement = items[-1]["text"]
                statement = re.sub(rf"^{title}[\s:,.]+", "", statement, flags=re.I)
                write(f"{title}  " + (statement[:185] + "..." if len(statement) > 185 else statement), small)
                overflow |= len(items) > 1 or len(statement) > 185
    heading("Presenting condition and latest assessment")
    if observations:
        beginning = describe(observations[0])
        write("Initial  " + (beginning[:270] + "..." if len(beginning) > 270 else beginning))
        overflow |= len(beginning) > 270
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
    interventions = [item for item in confirmed if item["kind"] in {"procedure", "medication"}
                     and item["assertion"] != "historical"]
    intervention_summary = sorted(interventions, key=timeline_order)[:4]
    reassessments = [item for item in confirmed if any(
        rel["type"] in {"reassesses", "reportedly_associated_with"} for rel in item.get("relationships", []))]
    reactions = [item for item in events if item["fields"].get("category") == "reaction"]
    course = reassessments[-1:] + reactions[-2:]
    if interventions and heading("Documented medications and procedures"):
        for event in intervention_summary:
            write(event_line(event), small)
        overflow |= len(interventions) > 4
    if course and heading("Changes and reported concerns"):
        for event in course:
            write(event_line(event), small)
        overflow |= len(reassessments) > 1 or len(reactions) > 2
    if (device or any(event["kind"] == "vital" for event in confirmed)) and heading("Initial and latest measurements"):
        spoken = [event for event in confirmed if event["kind"] == "vital"]
        for source, readings in (("Documented", spoken), ("SIMULATED", device)):
            labels = {}
            for event in readings:
                labels.setdefault(event["label"], []).append(event)
            for measurement, samples in labels.items():
                valid = [item for item in samples if item["fields"].get("value") is not None]
                if source == "Documented":
                    known = [item for item in valid if item.get("clinical_time")]
                    valid = sorted(known, key=timeline_order) if len(known) == len(valid) else valid
                reading = f"Initial {vital_value(valid[0])}" if valid else "No valid reading"
                if len(valid) > 1:
                    reading += f"  /  Latest {vital_value(valid[-1])}"
                if samples[-1]["fields"].get("value") is None:
                    reading += "  /  Most recent sample unavailable"
                if not write(f"{source}  |  {measurement}  |  {reading}", small):
                    overflow = True
    show_timeline = heading("Encounter timeline")
    shown = 0
    if show_timeline:
        already_listed = {item["id"] for item in intervention_summary + course}
        for event in sorted(events, key=timeline_order):
            if event["kind"] == "device" or event["id"] in already_listed:
                continue
            if event["verification"] == "confirmed" and event["fields"].get("category") in {
                "demographics", "incident", "history", "allergies", "pickup"
            }:
                continue
            if not write(event_line(event)):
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


def timeline_order(event: dict) -> tuple:
    clock = event.get("clinical_time")
    if clock and len(clock) == 5 and event["assertion"] != "historical":
        return 0, event.get("clinical_day_offset", 0), clock
    return 1, 0, event["created_at"]


def supplement_pdf(path: Path, record: dict) -> None:
    style = ParagraphStyle("Supplement", fontName="Helvetica", fontSize=10, leading=14, splitLongWords=True)
    header = ParagraphStyle("SupplementTitle", parent=style, fontName="Helvetica-Bold", fontSize=17, leading=22)
    content = [Paragraph("Detailed encounter record", header),
               Paragraph(escape(f"Synthetic patient {record['patient']['id']}"), style), Spacer(1, 12)]
    for event in record["events"]:
        content.append(Paragraph(escape(event_line(event)), style))
        if event["kind"] != "device" and event["kind"] != "observation":
            content.append(Paragraph(escape("Source: " + event["text"]), style))
        content.append(Spacer(1, 8))
    def footer(canvas, doc):
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(GRAY)
        canvas.drawString(42, 30, f"SecVerse  /  Synthetic patient {record['patient']['id']}")
        canvas.drawRightString(A4[0] - 42, 30, str(doc.page))

    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=42, rightMargin=42).build(
        content, onFirstPage=footer, onLaterPages=footer)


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
        if event["verification"] != "confirmed" or event["unresolved"]:
            continue
        common = {"id": event["id"], "subject": {"reference": patient_url}}
        kind, assertion = event["kind"], event["assertion"]
        if kind == "procedure" and assertion == "completed":
            resource = {**common, "resourceType": "Procedure", "status": "completed",
                        "code": {"text": event["label"]}, "encounter": {"reference": encounter_url}}
        elif kind == "medication" and assertion == "completed":
            fields = event["fields"]
            dose = fields["dose"]
            dosage = {"route": {"text": fields["route"]}}
            if "/" in dose:
                dosage["text"] = f"Exact stated dose {dose} {fields['dose_unit']}"
            else:
                dosage["dose"] = {"value": float(dose), "unit": fields["dose_unit"]}
            resource = {**common, "resourceType": "MedicationAdministration", "status": "completed",
                        "context": {"reference": encounter_url}, "medicationCodeableConcept": {"text": event["label"]},
                        "_effectiveDateTime": {"extension": [
                            {"url": "http://hl7.org/fhir/StructureDefinition/data-absent-reason", "valueCode": "unknown"}]},
                        "dosage": dosage}
        elif kind in {"finding", "observation", "vital"} and assertion in {"reported", "present", "observed"}:
            resource = {**common, "resourceType": "Observation", "status": "final",
                        "code": {"text": event["label"]}, "encounter": {"reference": encounter_url},
                        "valueString": describe(event)}
        else:
            continue
        if event.get("clinical_time"):
            resource["note"] = [{"text": f"Stated time {clinical_clock(event)}."}]
        resources.append(resource)
    return {"resourceType": "Bundle", "id": export_id, "type": "collection", "timestamp": timestamp,
            "meta": {"tag": [{"code": "fhir-lite", "display": "FHIR-lite / not validated as FHIR R4"},
                             {"code": "synthetic", "display": "Synthetic patient"}]},
            "entry": [{"resource": resource} for resource in resources]}


def validate_fhir_lite(bundle: dict) -> None:
    required = {"Patient": {"identifier"}, "Encounter": {"status", "subject", "period"},
                "Procedure": {"status", "code", "subject", "encounter"},
                "Observation": {"status", "code", "subject", "encounter", "valueString"},
                "MedicationAdministration": {"status", "medicationCodeableConcept", "subject", "context",
                                             "_effectiveDateTime", "dosage"}}
    if bundle.get("resourceType") != "Bundle" or bundle.get("type") != "collection":
        raise ValueError("Invalid FHIR-lite bundle")
    resources = [item["resource"] for item in bundle["entry"]]
    references = {f"{resource['resourceType']}/{resource['id']}" for resource in resources}
    if len(references) != len(resources):
        raise ValueError("Duplicate resources in FHIR-lite bundle")
    for item in resources:
        if not required.get(item["resourceType"], {None}) <= item.keys():
            raise ValueError(f"Incomplete FHIR-lite {item['resourceType']} resource")
        for key in ("subject", "encounter", "context"):
            if key in item and item[key].get("reference") not in references:
                raise ValueError("Unresolved reference in FHIR-lite bundle")


def fhir_document(record: dict, export_id: str, timestamp: str) -> dict:
    """Build a FHIR R4-shaped document Bundle with a Composition resource as the first entry."""
    base = fhir_lite(record, export_id, timestamp)
    resources = [item["resource"] for item in base["entry"]]
    identifier = record["id"]
    patient_ref = f"Patient/{identifier}"
    encounter_ref = f"Encounter/{identifier}"
    observations = [f"Observation/{r['id']}" for r in resources if r["resourceType"] == "Observation"]
    medications = [f"MedicationAdministration/{r['id']}" for r in resources
                   if r["resourceType"] == "MedicationAdministration"]
    procedures = [f"Procedure/{r['id']}" for r in resources if r["resourceType"] == "Procedure"]
    sections = []
    for title, refs in (
        ("Clinical observations and vitals", observations),
        ("Administered medications", medications),
        ("Procedures and interventions", procedures),
    ):
        if refs:
            sections.append({"title": title, "entry": [{"reference": ref} for ref in refs]})
    if not sections:
        sections.append({"title": "Clinical summary", "text": {"status": "generated", "div": "No confirmed clinical entries."}})
    composition = {
        "resourceType": "Composition",
        "id": f"comp-{export_id}",
        "status": "final" if record["status"] == "closed" else "preliminary",
        "type": {"text": "Prehospital Ambulance Handover Summary"},
        "subject": {"reference": patient_ref},
        "encounter": {"reference": encounter_ref},
        "date": timestamp,
        "author": [{"display": "SecVerse Edge Ambulance Workstation"}],
        "title": "Prehospital Clinical Handover Document",
        "section": sections,
    }
    ordered = [composition, *resources]
    return {
        "resourceType": "Bundle",
        "id": export_id,
        "type": "document",
        "timestamp": timestamp,
        "identifier": {"system": "urn:secverse:handover", "value": export_id},
        "meta": {"tag": [{"code": "fhir-r4-prototype", "display": "FHIR R4-shaped document / synthetic"},
                         {"code": "synthetic", "display": "Synthetic patient"}]},
        "entry": [{"fullUrl": f"urn:secverse:{res['resourceType']}/{res['id']}", "resource": res} for res in ordered],
    }


def validate_fhir_document(bundle: dict) -> None:
    """Validate that a FHIR document Bundle starts with a Composition and resolves all section references."""
    if bundle.get("resourceType") != "Bundle" or bundle.get("type") != "document":
        raise ValueError("Invalid FHIR document bundle")
    entries = bundle.get("entry") or []
    if not entries or entries[0].get("resource", {}).get("resourceType") != "Composition":
        raise ValueError("FHIR document bundle must start with a Composition resource")
    resources = [item["resource"] for item in entries]
    references = {f"{res['resourceType']}/{res['id']}" for res in resources}
    comp = resources[0]
    for key in ("subject", "encounter"):
        if comp.get(key, {}).get("reference") not in references:
            raise ValueError(f"Composition missing valid {key} reference")
    for section in comp.get("section", []):
        for ref_obj in section.get("entry", []):
            if ref_obj.get("reference") not in references:
                raise ValueError("Unresolved section reference in Composition")


def export_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_export(folder: Path, hashes: dict[str, str]) -> bool:
    if not hashes:
        return False
    allowed = {"handover.pdf", "supplement.pdf", "encounter.json", "fhir-lite.json"}
    if not {"handover.pdf", "encounter.json", "fhir-lite.json"} <= hashes.keys() <= allowed:
        return False
    return all((folder / name).is_file() and export_hash(folder / name) == digest for name, digest in hashes.items())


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
        bundle = fhir_lite(record, report_id, generated_at)
        validate_fhir_lite(bundle)
        for name, content in (("encounter.json", payload), ("fhir-lite.json", bundle)):
            (staging / name).write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        hashes = {path.name: export_hash(path) for path in sorted(staging.iterdir())}
        (staging / "manifest.json").write_text(json.dumps({"report_id": report_id, "sha256": hashes}, indent=2) + "\n",
                                               encoding="utf-8")
        staging.rename(final)
        try:
            store.save(record, "report_exported", {"report_id": report_id, "status": status,
                                                   "files": [*hashes, "manifest.json"], "sha256": hashes})
        except Exception:
            final.rename(staging)
            raise
    return Export(final, status, report_id)
