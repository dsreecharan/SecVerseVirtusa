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

from app.encounters import (PENDING, completed_interventions, describe, medication_details,
                            narration_clinical_time, utterance_capture_times)
from app.storage import Store, utc_now

NAVY = colors.HexColor("#0B1E3B")
TEAL = colors.HexColor("#1D4ED8")
GRAY = colors.HexColor("#64748B")
AMBER = colors.HexColor("#B45309")
INTERVENTION_BAND = colors.HexColor("#E8F0FC")
REVIEW_BAND = colors.HexColor("#FEF3C7")
INTERVENTION_HEADINGS = {"medication": "Medications administered", "procedure": "Procedures performed"}


@dataclass(frozen=True)
class Export:
    folder: Path
    status: str
    report_id: str
    encounter_id: str | None = None


def requires_review(event: dict) -> bool:
    return event["verification"] in PENDING or (
        event["verification"] == "confirmed"
        and (event["assertion"] in {"uncertain", "unknown"} or bool(event["unresolved"]))
    )


def report_status(record: dict) -> str:
    verified = any(event["verification"] == "confirmed" for event in record["events"])
    pending = any(requires_review(event) for event in record["events"])
    return "REVIEWED" if record["status"] == "closed" and verified and not pending else "DRAFT / UNRESOLVED"


def clinical_clock(event: dict, captured_at: str | None = None, *, local: bool = False) -> str:
    if narration_time := narration_clinical_time(event, captured_at):
        timestamp = datetime.fromisoformat(narration_time)
        clock = (timestamp.astimezone().strftime("%d %b %H:%M:%S") if local else
                 timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))
        return f"{clock} (narration)"
    time = event.get("clinical_time") or event.get("time_expression") or "Time unknown"
    if day := event.get("clinical_day_offset"):
        time += f" ({day:+d} day)"
    if event.get("time_source") == "relative_to_stated_clock":
        time += " (relative)"
    return time


def event_line(event: dict, captured_at: str | None = None) -> str:
    time = clinical_clock(event, captured_at)
    if event["kind"] == "device":
        value = event["fields"]["value"]
        reading = f"{value} {event['fields']['unit']}" if value is not None else "unavailable, poor signal"
        return f"{time} | TELEMETRY | {event['label']} {reading}"
    return f"{time} | {event['verification'].upper()} | {describe(event)}"


def intervention_markup(event: dict, captured_at: str | None = None) -> str:
    label = event["label"]
    label = f"<b>{escape(label[:1].upper() + label[1:])}</b>"
    if event["kind"] == "medication":
        if details := medication_details(event, compact=True):
            label += " — <b>" + escape(", ".join(details)) + "</b>"
    else:
        site = " ".join(event["fields"].get(key, "") for key in ("laterality", "site")).strip()
        if site:
            label += " — " + escape(site)
    clock = clinical_clock(event, captured_at)
    return label if clock == "Time unknown" else f'{label}  |  <font color="#576476">{escape(clock)}</font>'


def vital_value(event: dict, captured_at: str | None = None) -> str:
    fields = event["fields"]
    raw_time = event.get("clinical_time")
    if narration_clinical_time(event, captured_at):
        time = clinical_clock(event, captured_at)
    elif raw_time and "T" in raw_time:
        time = datetime.fromisoformat(raw_time).astimezone(timezone.utc).strftime("%H:%M:%S UTC")
    else:
        time = raw_time or "time unknown"
    value = (f"{fields['value']} {fields.get('unit', '(unit unrecorded)')}"
             if fields.get("value") is not None else "unavailable")
    return f"{value} ({time})"


def _short_clock(iso_or_clock: str | None) -> str:
    """Format timestamps concisely as HH:MM (or DD Mon HH:MM) for rapid ED scanning."""
    if not iso_or_clock:
        return "—"
    if len(iso_or_clock) <= 8:
        return iso_or_clock
    try:
        dt = datetime.fromisoformat(iso_or_clock.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%d %b %H:%M")
    except ValueError:
        return iso_or_clock


_NOISE_PATTERNS = re.compile(
    r"^(?:confirm(?:ed|ing)?|read\s*back|pending|inform|and\s+(?:follow|from|firm)|if[,\s]*um|"
    r"yes|no|okay|ok|skip|cancel|stop|start\s+new|close\s+encounter|they\s+are\s+pending)\b",
    re.I,
)


def _is_chatter_event(event: dict) -> bool:
    """Return True for verbatim ASR voice-command/filler fragments that carry no clinical facts."""
    if event.get("documentation_quality") != "verbatim":
        return False
    if event.get("fields") or event.get("kind") in {"medication", "procedure", "vital", "device"}:
        return False
    text = (event.get("label") or event.get("text") or "").strip(" .,!?")
    if not text:
        return True
    if _NOISE_PATTERNS.match(text):
        return True
    words = text.split()
    return len(words) <= 2 and not event.get("entities")


def _clean_incident_text(title: str, raw: str) -> str:
    text = re.sub(rf"^{title}[\s:,.]+", "", raw.strip(), flags=re.I)
    text = re.sub(r"^(?:the\s+location|location)\s+", "", text, flags=re.I)
    return text[:1].upper() + text[1:] if text else raw


def summary_pdf(path: Path, record: dict, status: str, report_id: str, generated_at: str) -> bool:
    """Render a concise, 10-second scannable one-page ED ambulance handover PDF."""
    page = Canvas(str(path), pagesize=A4)
    page.setTitle("Ambulance Handover")
    width, height = A4
    margin = 36
    usable = width - 2 * margin
    is_reviewed = status == "REVIEWED"

    # Compact top banner (62pt) with clear verification status badge
    page.setFillColor(NAVY)
    page.rect(0, height - 62, width, 62, fill=1, stroke=0)
    page.setFillColor(colors.white)
    page.setFont("Helvetica-Bold", 16)
    page.drawString(margin, height - 30, "AMBULANCE HANDOVER")
    page.setFillColor(colors.HexColor("#93C5FD"))
    page.setFont("Helvetica", 9)
    patient = record["patient"]
    meta_parts = [f"Patient {patient['id']}"]
    if patient.get("age"):
        meta_parts.append(f"Age {patient['age']}y")
    if patient.get("provisional_identifier"):
        meta_parts.append(f"ID {patient['provisional_identifier']}")
    opened_short = _short_clock(record.get("started_at"))
    closed_short = _short_clock(record.get("closed_at")) if record.get("closed_at") else "Open"
    meta_parts.append(f"In {opened_short} -> Out {closed_short}")
    page.drawString(margin, height - 47, "   •   ".join(meta_parts))

    badge_text = "VERIFIED" if is_reviewed else "DRAFT — CHECK UNCONFIRMED"
    badge_bg = TEAL if is_reviewed else AMBER
    badge_w = page.stringWidth(badge_text, "Helvetica-Bold", 8.5) + 18
    page.setFillColor(badge_bg)
    page.roundRect(width - margin - badge_w, height - 43, badge_w, 20, 4, fill=1, stroke=0)
    page.setFillColor(colors.white)
    page.setFont("Helvetica-Bold", 8.5)
    page.drawCentredString(width - margin - badge_w / 2, height - 36, badge_text)

    normal = ParagraphStyle("Handover", fontName="Helvetica", fontSize=9.5, leading=13, textColor=NAVY,
                            splitLongWords=True)
    small = ParagraphStyle("Meta", parent=normal, fontSize=8.5, leading=11.5, textColor=GRAY)
    featured = ParagraphStyle("Intervention", parent=normal, leftIndent=8)
    y = height - 78
    overflow = False

    def write_paragraph(paragraph, minimum_y=64, gap=4):
        nonlocal y, overflow
        _, used = paragraph.wrap(usable, height)
        if y - used < minimum_y:
            overflow = True
            return False
        paragraph.drawOn(page, margin, y - used)
        y -= used + gap
        return True

    def write(text, style=normal):
        return write_paragraph(Paragraph(escape(text), style))

    def heading(label, *, band=None, color=TEAL):
        nonlocal y, overflow
        if y < 92:
            overflow = True
            return False
        y -= 10
        offset = 0
        if band:
            offset = 8
            page.setFillColor(band)
            page.rect(margin, y - 5, usable, 17, stroke=0, fill=1)
            page.setFillColor(color)
            page.rect(margin, y - 5, 3, 17, stroke=0, fill=1)
        page.setFillColor(color)
        page.setFont("Helvetica-Bold", 9)
        page.drawString(margin + offset, y - 1, label.upper())
        y -= 11 if band else 7
        return True

    capture_times = utterance_capture_times(record)
    events = [event for event in record["events"] if event["verification"] not in {"rejected", "superseded", "deleted"}]
    pending = [event for event in events if event["verification"] in PENDING]
    confirmed = [event for event in events if event["verification"] == "confirmed"]
    interventions = completed_interventions(confirmed)

    # 1. Incident & Allergies (concise first-glance triage facts)
    background = (
        ("Incident", [item for item in confirmed if item["fields"].get("category") == "incident"]),
        ("Pickup", [item for item in confirmed if item["fields"].get("category") == "pickup"]),
        ("Allergies", [item for item in confirmed if item["fields"].get("category") == "allergies"]),
        ("History", [item for item in confirmed if item["fields"].get("category") == "history"
                     or item["assertion"] == "historical"]),
    )
    if any(items for _, items in background) and heading("1. Incident & Allergies"):
        for title, items in background:
            if items:
                statement = _clean_incident_text(title, items[-1]["text"])
                clipped = statement[:160] + "..." if len(statement) > 160 else statement
                write_paragraph(Paragraph(f"<b>{escape(title)}:</b> {escape(clipped)}", normal), gap=3)
                overflow |= len(items) > 1 or len(statement) > 160

    # 2. Clinical Findings (structured findings first; excludes ASR voice-command chatter)
    clinical_findings = [
        event for event in confirmed
        if event["kind"] in {"finding", "observation"}
        and not event["fields"].get("category")
        and event["assertion"] != "historical"
        and not _is_chatter_event(event)
    ]
    clinical_findings.sort(key=lambda e: (0 if e["kind"] == "finding" else 1, timeline_order(e)))
    if clinical_findings and heading("2. Key Findings"):
        for event in clinical_findings[:4]:
            tag = ""
            if event["assertion"] == "negated":
                tag = " <b>[NONE / DENIED]</b>"
            elif event["assertion"] in {"uncertain", "unknown"}:
                tag = " [Uncertain]"
            summary_txt = describe(event)
            write_paragraph(Paragraph(f"• {escape(summary_txt)}{tag}", featured), gap=2.5)
        if len(clinical_findings) > 4:
            overflow = True

    # 3. Vitals Snapshot (compact 2-column grid — Initial -> Latest, no duplicate timestamps)
    device = [event for event in events if event["kind"] == "device"]
    spoken_vitals = [event for event in confirmed if event["kind"] == "vital"]
    vital_entries: list[tuple[str, str]] = []
    seen_labels: set[str] = set()
    for source, readings in (("Doc", spoken_vitals), ("Mon", device)):
        grouped: dict[str, list[dict]] = {}
        for event in readings:
            grouped.setdefault(event["label"], []).append(event)
        for measurement, samples in grouped.items():
            valid = [item for item in samples if item["fields"].get("value") is not None]
            if not valid:
                continue
            if source == "Doc":
                known = [item for item in valid if item.get("clinical_time")]
                valid = sorted(known, key=timeline_order) if len(known) == len(valid) else valid
            first_v = str(valid[0]["fields"]["value"])
            last_v = str(valid[-1]["fields"]["value"])
            unit = valid[-1]["fields"].get("unit", "")
            if unit == "beats per minute":
                unit = "bpm"
            elif unit == "breaths/min":
                unit = "/min"
            val_text = f"{first_v} {unit}".strip() if first_v == last_v else f"{first_v} -> {last_v} {unit}".strip()
            short_name = measurement.replace("Blood Pressure", "BP").replace("Blood pressure", "BP") \
                .replace("Heart Rate", "HR").replace("Heart rate", "HR") \
                .replace("Respiratory rate", "RR").replace("Temperature", "Temp").replace("Blood glucose", "Glucose")
            key = short_name.lower()
            if key in seen_labels:
                short_name = f"{short_name} ({source})"
            seen_labels.add(key)
            vital_entries.append((short_name, val_text))

    if vital_entries and heading("3. Vitals (First -> Latest)"):
        col_w = usable / 2
        row_h = 15
        for idx in range(0, len(vital_entries), 2):
            if y - row_h < 68:
                overflow = True
                break
            for col in range(2):
                if idx + col < len(vital_entries):
                    vname, vval = vital_entries[idx + col]
                    x = margin + col * col_w
                    page.setFillColor(GRAY)
                    page.setFont("Helvetica-Bold", 8.5)
                    page.drawString(x, y - 10, f"{vname}:")
                    offset_x = page.stringWidth(f"{vname}: ", "Helvetica-Bold", 8.5)
                    page.setFillColor(NAVY)
                    page.setFont("Helvetica-Bold", 9.5)
                    page.drawString(x + offset_x, y - 10, vval)
            y -= row_h
        y -= 3

    # 4. Medications & Procedures (only show sections with data; keep exact markup format)
    has_meds = bool(interventions["medication"])
    has_procs = bool(interventions["procedure"])
    if (has_meds or has_procs) and heading("4. Treatments Given", band=INTERVENTION_BAND):
        for kind in ("medication", "procedure"):
            rows = sorted(interventions[kind], key=timeline_order)
            floor = max(72, y - 90)
            for index, event in enumerate(rows):
                line = intervention_markup(event, capture_times.get(event.get("utterance_id")))
                if not write_paragraph(Paragraph("•  " + line, featured), floor):
                    write(f"{len(rows) - index} more listed in supplement.pdf.", small)
                    break
    elif not has_meds and not has_procs:
        if heading("4. Treatments Given"):
            write("None confirmed on scene.", small)

    # Unconfirmed interventions — list actual pending items clearly so ER staff know what to verify
    review_interventions = [
        event for event in events
        if event["kind"] in INTERVENTION_HEADINGS and requires_review(event)
    ]
    if review_interventions and heading("Verify Pending Interventions", band=REVIEW_BAND, color=AMBER):
        for event in review_interventions[:4]:
            write_paragraph(Paragraph("•  " + escape(describe(event)), featured), gap=2.5)
        if len(review_interventions) > 4:
            write(f"+ {len(review_interventions) - 4} more unconfirmed in supplement.pdf.", small)
            overflow = True

    # 5. Reactions / Reassessments / Clinical Timeline (filtered of voice noise)
    reassessments = [item for item in confirmed if any(
        rel["type"] in {"reassesses", "reportedly_associated_with"} for rel in item.get("relationships", []))]
    reactions = [item for item in events if item["fields"].get("category") == "reaction"]
    course = reassessments[-1:] + reactions[-2:]
    if course and heading("Clinical Changes"):
        for event in course:
            write(event_line(event, capture_times.get(event.get("utterance_id"))), small)
        overflow |= len(reassessments) > 1 or len(reactions) > 2

    already_listed = {item["id"] for group in interventions.values() for item in group}
    already_listed.update(item["id"] for item in course)
    already_listed.update(item["id"] for item in clinical_findings[:4])
    timeline = [
        event for event in sorted(events, key=timeline_order)
        if event["kind"] != "device"
        and event["id"] not in already_listed
        and not _is_chatter_event(event)
        and not (event["verification"] == "confirmed" and event["fields"].get("category") in {
            "demographics", "incident", "history", "allergies", "pickup"
        })
    ]
    if timeline and heading("5. Other Recorded Events"):
        for event in timeline[:5]:
            t_clock = clinical_clock(event, capture_times.get(event.get("utterance_id")), local=True)
            t_short = t_clock.split(" (")[0]
            if not write(f"{t_short}  •  {describe(event)}", small):
                break
        if len(timeline) > 5:
            overflow = True

    if len(device) > 2 or pending:
        overflow |= len(device) > 2
    unresolved = Counter(field.replace("_", " ") for event in pending for field in event["unresolved"])
    if (pending or unresolved) and y > 82:
        bits = []
        if pending:
            bits.append(f"{len(pending)} pending review")
        if unresolved:
            bits.append("missing: " + ", ".join(f"{k} ({v})" for k, v in sorted(unresolved.items())))
        write("Note: " + " • ".join(bits), small)

    if overflow:
        page.setFillColor(AMBER)
        page.setFont("Helvetica-Bold", 8.5)
        page.drawString(margin, 52, "Full timeline & raw telemetry in supplement.pdf")

    page.setStrokeColor(colors.HexColor("#CBD5E1"))
    page.line(margin, 42, width - margin, 42)
    page.setFillColor(GRAY)
    page.setFont("Helvetica", 8)
    page.drawString(margin, 28, f"Case {report_id[:8]}   •   Generated {_short_clock(generated_at)}")
    page.drawRightString(width - margin, 28, "Page 1 / 1")
    page.save()
    return overflow


def timeline_order(event: dict) -> tuple:
    clock = event.get("clinical_time")
    if clock and len(clock) == 5 and event["assertion"] != "historical":
        return 0, event.get("clinical_day_offset", 0), clock
    narration = narration_clinical_time(event)
    return 1, 0, narration or event["created_at"]


def supplement_pdf(path: Path, record: dict) -> None:
    style = ParagraphStyle("Supplement", fontName="Helvetica", fontSize=10, leading=14, splitLongWords=True)
    header = ParagraphStyle("SupplementTitle", parent=style, fontName="Helvetica-Bold", fontSize=17, leading=22)
    content = [Paragraph("Detailed encounter record", header),
               Paragraph(escape(f"Emergency case {record['patient']['id']}"), style), Spacer(1, 12)]
    capture_times = utterance_capture_times(record)
    group_title = ParagraphStyle("InterventionGroup", parent=style, fontName="Helvetica-Bold",
                                 textColor=TEAL, spaceBefore=8, spaceAfter=5, keepWithNext=True)
    groups = completed_interventions(record["events"])
    for kind, title in INTERVENTION_HEADINGS.items():
        content.append(Paragraph(title, group_title))
        if not groups[kind]:
            content.append(Paragraph("None confirmed.", style))
        for event in sorted(groups[kind], key=timeline_order):
            line = intervention_markup(event, capture_times.get(event.get("utterance_id")))
            content.append(Paragraph("•  " + line, style))
    content.append(Paragraph("Full encounter timeline", group_title))
    for event in record["events"]:
        if event["verification"] == "deleted":
            continue
        captured_at = capture_times.get(event.get("utterance_id"))
        content.append(Paragraph(escape(event_line(event, captured_at)), style))
        if event["kind"] != "device" and event["kind"] != "observation":
            content.append(Paragraph(escape("Source: " + event["text"]), style))
        content.append(Spacer(1, 8))
    def footer(canvas, doc):
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(GRAY)
        canvas.drawString(42, 30, f"SecVerse  /  Emergency case {record['patient']['id']}")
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
    capture_times = utterance_capture_times(record)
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
        captured_at = capture_times.get(event.get("utterance_id"))
        if narration_clinical_time(event, captured_at):
            resource["note"] = [{"text": f"Clinical time {clinical_clock(event, captured_at)}."}]
        elif event.get("clinical_time"):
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
    exported_record = {**record, "events": [event for event in record["events"] if event["verification"] != "deleted"]}
    payload = {"schema_version": "1.0", "export_id": report_id, "generated_at": generated_at,
               "report_status": status, "encounter": exported_record, "audit": audit}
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
    return Export(final, status, report_id, encounter_id)
