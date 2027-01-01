from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.encounters import (PENDING, completed_interventions, describe, medication_details,
                            narration_clinical_time, utterance_capture_times)
from app.storage import Store, utc_now

IST = timezone(timedelta(hours=5, minutes=30))
NAVY = colors.HexColor("#0B1E3B")
TEAL = colors.HexColor("#1D4ED8")
GRAY = colors.HexColor("#64748B")
AMBER = colors.HexColor("#B45309")
RED = colors.HexColor("#BE123C")
INTERVENTION_BAND = colors.HexColor("#E8F0FC")
REVIEW_BAND = colors.HexColor("#FEF3C7")
MAJOR_BAND = colors.HexColor("#FFF1F2")
ROW_ALT = colors.HexColor("#F8FAFC")
BORDER_GRAY = colors.HexColor("#E2E8F0")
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


def _parse_iso_ist(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except ValueError:
        return None


def clinical_clock(event: dict, captured_at: str | None = None, *, local: bool = False) -> str:
    if narration_time := narration_clinical_time(event, captured_at):
        dt = _parse_iso_ist(narration_time)
        if dt is not None:
            clock = dt.strftime("%d %b %H:%M:%S IST") if local else dt.strftime("%Y-%m-%d %H:%M:%S IST")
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
        time = clinical_clock(event, captured_at, local=True)
    elif raw_time and "T" in raw_time:
        dt = _parse_iso_ist(raw_time)
        time = dt.strftime("%H:%M:%S IST") if dt else raw_time
    else:
        time = raw_time or "time unknown"
    value = (f"{fields['value']} {fields.get('unit', '(unit unrecorded)')}"
             if fields.get("value") is not None else "unavailable")
    return f"{value} ({time})"


def _short_clock(iso_or_clock: str | None, *, include_year: bool = False, include_seconds: bool = False) -> str:
    """Format timestamps cleanly in IST (UTC+05:30)."""
    if not iso_or_clock:
        return "—"
    if len(iso_or_clock) <= 8:
        return f"{iso_or_clock} IST" if "IST" not in iso_or_clock else iso_or_clock
    dt = _parse_iso_ist(iso_or_clock)
    if dt is None:
        return iso_or_clock
    fmt = "%d %b %Y %H:%M" if include_year else "%d %b %H:%M"
    if include_seconds:
        fmt += ":%S"
    return f"{dt.strftime(fmt)} IST"


_NOISE_PATTERNS = re.compile(
    r"^(?:confirm(?:ed|ing| all)?|read\s*back|pending(?:\s+entries)?|inform|and\s+(?:follow|from|firm)|if[,\s]*um|"
    r"yes|no|is|are|the|okay|ok|skip|cancel|stop|start\s+new|close\s+encounter|they\s+are\s+pending)\b",
    re.I,
)
_STOPWORD_LABELS = {"confirm", "is", "no", "yes", "and", "from", "the", "a", "an", "to", "in", "of", "for", "um"}


def _is_chatter_event(event: dict) -> bool:
    """Return True for ASR command fragments or stray 1-word partial spans without clinical facts."""
    if event.get("kind") in {"medication", "procedure", "vital", "device"}:
        return False
    label = (event.get("label") or "").strip(" .,!?")
    text = (event.get("text") or "").strip(" .,!?")
    if label.casefold() in _STOPWORD_LABELS and not event.get("fields"):
        return True
    if _NOISE_PATTERNS.match(label) or _NOISE_PATTERNS.match(text):
        return not bool(event.get("fields"))
    if event.get("documentation_quality") == "verbatim" and not event.get("fields"):
        return len(text.split()) <= 2 and not event.get("entities")
    return False


def _clean_incident_text(title: str, raw: str) -> str:
    text = re.sub(rf"^{title}[\s:,.]+", "", raw.strip(), flags=re.I)
    text = re.sub(r"^(?:the\s+location|location)\s+", "", text, flags=re.I)
    return text[:1].upper() + text[1:] if text else raw


def _parse_num(val) -> float | None:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def _parse_bp(val) -> tuple[float, float] | None:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", str(val or ""))
    return (float(m.group(1)), float(m.group(2))) if m else None


def _analyze_vital_major(short_name: str, samples: list[dict], unit: str) -> str | None:
    """Detect clinically critical thresholds or major shifts across a vital-sign series."""
    valid = [s for s in samples if s["fields"].get("value") is not None]
    if not valid:
        return None
    first_val = str(valid[0]["fields"]["value"])
    last_val = str(valid[-1]["fields"]["value"])
    key = short_name.lower()
    reasons: list[str] = []

    if key.startswith("bp"):
        bp0 = _parse_bp(first_val)
        bp1 = _parse_bp(last_val)
        if bp0 and bp1:
            ds = bp1[0] - bp0[0]
            dd = bp1[1] - bp0[1]
            if bp1[0] < 90 or bp0[0] < 90:
                reasons.append("Hypotension (<90 SBP)")
            elif bp1[0] >= 160 or bp0[0] >= 160:
                reasons.append("Hypertension (>=160 SBP)")
            if abs(ds) >= 15 or abs(dd) >= 10:
                reasons.append(f"shift {ds:+.0f}/{dd:+.0f} mmHg")
    else:
        nums = [n for s in valid if (n := _parse_num(s["fields"]["value"])) is not None]
        if nums:
            n0, n1 = nums[0], nums[-1]
            hi, lo = max(nums), min(nums)
            delta = n1 - n0
            if key.startswith("hr"):
                if hi >= 100:
                    reasons.append(f"Tachycardia (peak {hi:.0f} bpm)")
                elif lo < 55:
                    reasons.append(f"Bradycardia (low {lo:.0f} bpm)")
                if abs(delta) >= 5:
                    reasons.append(f"change {delta:+.0f} bpm")
            elif key.startswith("spo2"):
                if lo < 94:
                    reasons.append(f"Hypoxia (low {lo:.0f}%)")
                if abs(delta) >= 3:
                    reasons.append(f"change {delta:+.0f}%")
            elif key.startswith("rr"):
                if hi >= 22:
                    reasons.append(f"Tachypnea (peak {hi:.0f}/min)")
                elif lo < 10:
                    reasons.append(f"Bradypnea (low {lo:.0f}/min)")
                if abs(delta) >= 3:
                    reasons.append(f"change {delta:+.0f}/min")
            elif key.startswith("temp"):
                if hi >= 38.0:
                    reasons.append(f"Fever ({hi:.1f} C)")
                elif lo <= 35.5:
                    reasons.append(f"Hypothermia ({lo:.1f} C)")
                if abs(delta) >= 0.5:
                    reasons.append(f"change {delta:+.1f} C")
            elif key.startswith("glucose"):
                if lo < 70:
                    reasons.append(f"Hypoglycemia ({lo:.0f} mg/dL)")
                elif hi >= 200:
                    reasons.append(f"Hyperglycemia ({hi:.0f} mg/dL)")
                if abs(delta) >= 30:
                    reasons.append(f"change {delta:+.0f} mg/dL")

    if not reasons:
        return None
    progression = f"{first_val} -> {last_val} {unit}".strip() if first_val != last_val else f"{last_val} {unit}".strip()
    return f"{short_name}: {progression} ({'; '.join(reasons)})"


def _is_major_timeline_event(event: dict) -> bool:
    """Return True if an encounter event warrants automatic highlighting in the Event Timeline."""
    kind = event.get("kind")
    if kind in {"medication", "procedure"}:
        return True
    category = (event.get("fields") or {}).get("category", "")
    if category in {"incident", "reaction", "allergies"}:
        return True
    if kind == "finding":
        sev = str((event.get("fields") or {}).get("severity", "")).lower()
        lbl = (event.get("label") or "").lower()
        if sev in {"severe", "critical"} or event.get("assertion") == "negated":
            return True
        if any(w in lbl for w in ("chest pain", "breath", "bleed", "unresponsive", "arrest", "shock", "fracture", "pain")):
            return True
    if kind == "vital":
        lbl = (event.get("label") or "").lower()
        val = str((event.get("fields") or {}).get("value", ""))
        bp = _parse_bp(val)
        if bp and (bp[0] < 90 or bp[0] >= 160):
            return True
        num = _parse_num(val)
        if num is not None:
            if ("spo2" in lbl or "saturation" in lbl) and num < 94:
                return True
            if ("heart" in lbl or "pulse" in lbl) and (num >= 100 or num < 55):
                return True
            if ("glucose" in lbl or "sugar" in lbl) and (num < 70 or num >= 200):
                return True
            if "temp" in lbl and (num >= 38.0 or num <= 35.5):
                return True
            if "respirat" in lbl and (num >= 22 or num < 10):
                return True
    return False


def _short_event_time(event: dict, capture_times: dict[str, str]) -> str:
    captured = capture_times.get(event.get("utterance_id"))
    if narration_time := narration_clinical_time(event, captured):
        return _short_clock(narration_time, include_seconds=True)
    raw = event.get("clinical_time")
    if raw and "T" in raw:
        return _short_clock(raw, include_seconds=True)
    if raw:
        return f"{raw} IST" if "IST" not in raw else raw
    return _short_clock(event.get("created_at"), include_seconds=True)


def _event_sort_key(event: dict) -> tuple:
    return (0 if narration_clinical_time(event) else 1, timeline_order(event))


def summary_pdf(path: Path, record: dict, status: str, report_id: str, generated_at: str) -> bool:
    """Render a clean multi-page ED handover PDF with IST times, major vital changes, and highlighted full Event Timeline."""
    width, height = A4
    margin = 34
    usable = width - 2 * margin
    is_reviewed = status == "REVIEWED"

    normal = ParagraphStyle("Handover", fontName="Helvetica", fontSize=9.5, leading=13, textColor=NAVY,
                            splitLongWords=True)
    small = ParagraphStyle("Meta", parent=normal, fontSize=8.5, leading=11.5, textColor=GRAY)
    white_title = ParagraphStyle("BannerTitle", parent=normal, fontName="Helvetica-Bold", fontSize=14, leading=17,
                                 textColor=colors.white)
    white_sub = ParagraphStyle("BannerSub", parent=normal, fontSize=8.5, leading=11.5,
                               textColor=colors.HexColor("#BFDBFE"))
    badge_style = ParagraphStyle("Badge", parent=normal, fontName="Helvetica-Bold", fontSize=8, leading=10,
                                 textColor=colors.white, alignment=1)
    sec_style = ParagraphStyle("Sec", parent=normal, fontName="Helvetica-Bold", fontSize=9, leading=12,
                               textColor=TEAL, spaceBefore=9, spaceAfter=4, keepWithNext=True)
    amber_sec = ParagraphStyle("AmberSec", parent=sec_style, textColor=AMBER)
    cell_text = ParagraphStyle("CellText", parent=normal, fontSize=8.8, leading=12)
    cell_time = ParagraphStyle("CellTime", parent=normal, fontName="Helvetica-Bold", fontSize=8, leading=11,
                               textColor=GRAY)

    patient = record["patient"]
    meta_bits = [f"Patient {patient['id']}"]
    if patient.get("age"):
        meta_bits.append(f"Age {patient['age']}y")
    if patient.get("provisional_identifier"):
        meta_bits.append(f"ID {patient['provisional_identifier']}")
    opened_ist = _short_clock(record.get("started_at"), include_year=True)
    closed_ist = _short_clock(record.get("closed_at"), include_year=False) if record.get("closed_at") else "Open"
    meta_bits.append(f"{opened_ist} -> {closed_ist}")

    badge_text = "VERIFIED" if is_reviewed else "DRAFT — UNCONFIRMED"
    badge_tbl = Table([[Paragraph(badge_text, badge_style)]], colWidths=[126])
    badge_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TEAL if is_reviewed else AMBER),
        ("ROUNDEDCORNERS", [4, 4, 4, 4]),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    banner = Table(
        [[Paragraph("AMBULANCE HANDOVER", white_title), badge_tbl],
         [Paragraph(escape("   •   ".join(meta_bits)), white_sub), ""]],
        colWidths=[usable - 134, 134],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), NAVY),
        ("SPAN", (0, 1), (1, 1)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, 0), 10),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
        ("TOPPADDING", (0, 1), (-1, 1), 2),
    ]))

    story: list = [banner, Spacer(1, 6)]

    capture_times = utterance_capture_times(record)
    all_events = [e for e in record["events"] if e["verification"] not in {"rejected", "superseded", "deleted"}]
    pending = [e for e in all_events if e["verification"] in PENDING]
    confirmed = [e for e in all_events if e["verification"] == "confirmed"]
    interventions = completed_interventions(confirmed)

    # 1. Incident & Allergies
    background = (
        ("Incident", [item for item in confirmed if item["fields"].get("category") == "incident"]),
        ("Pickup", [item for item in confirmed if item["fields"].get("category") == "pickup"]),
        ("Allergies", [item for item in confirmed if item["fields"].get("category") == "allergies"]),
        ("History", [item for item in confirmed if item["fields"].get("category") == "history"
                     or item["assertion"] == "historical"]),
    )
    if any(items for _, items in background):
        story.append(Paragraph("1. INCIDENT & ALLERGIES", sec_style))
        for title, items in background:
            if items:
                statement = _clean_incident_text(title, items[-1]["text"])
                story.append(Paragraph(f"<b>{escape(title)}:</b> {escape(statement)}", normal))

    # 2. Key Clinical Findings (excludes chatter & duplicate partial stopword spans)
    clinical_findings = [
        e for e in confirmed
        if e["kind"] in {"finding", "observation"}
        and not e["fields"].get("category")
        and e["assertion"] != "historical"
        and not _is_chatter_event(e)
    ]
    by_utt: dict[str, dict] = {}
    unique_findings: list[dict] = []
    for e in clinical_findings:
        uid = e.get("utterance_id")
        if uid and e.get("assertion") == "negated":
            prev = by_utt.get(f"{uid}:neg")
            if prev is None or e.get("documentation_quality") == "structured":
                by_utt[f"{uid}:neg"] = e
        else:
            unique_findings.append(e)
    unique_findings.extend(by_utt.values())
    unique_findings.sort(key=lambda e: (0 if e["kind"] == "finding" else 1, timeline_order(e)))

    if unique_findings:
        story.append(Paragraph("2. KEY CLINICAL FINDINGS", sec_style))
        for e in unique_findings[:5]:
            tag = " <b>[NONE / DENIED]</b>" if e["assertion"] == "negated" else (
                " [Uncertain]" if e["assertion"] in {"uncertain", "unknown"} else ""
            )
            story.append(Paragraph(f"• {escape(describe(e))}{tag}", normal))

    # 3. Vitals & Major Changes (clean 2-column Table + Major Change highlight strip)
    device = [e for e in all_events if e["kind"] == "device"]
    spoken_vitals = [e for e in confirmed if e["kind"] == "vital"]
    vital_entries: list[tuple[str, str]] = []
    major_vital_alerts: list[str] = []
    seen_labels: set[str] = set()
    for source, readings in (("Doc", spoken_vitals), ("Mon", device)):
        grouped: dict[str, list[dict]] = {}
        for e in readings:
            grouped.setdefault(e["label"], []).append(e)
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
            short_name = (
                measurement.replace("Blood Pressure", "BP").replace("Blood pressure", "BP")
                .replace("Heart Rate", "HR").replace("Heart rate", "HR")
                .replace("Respiratory rate", "RR").replace("Temperature", "Temp").replace("Blood glucose", "Glucose")
            )
            key = short_name.lower()
            if key in seen_labels:
                short_name = f"{short_name} ({source})"
            seen_labels.add(key)
            vital_entries.append((short_name, val_text))
            if alert := _analyze_vital_major(short_name, valid, unit):
                major_vital_alerts.append(alert)

    if vital_entries:
        story.append(Paragraph("3. VITALS (FIRST -> LATEST)", sec_style))
        rows = []
        for idx in range(0, len(vital_entries), 2):
            pair = []
            for col in range(2):
                if idx + col < len(vital_entries):
                    vn, vv = vital_entries[idx + col]
                    pair.append(Paragraph(f"<font color='#64748B'><b>{escape(vn)}:</b></font> <b>{escape(vv)}</b>", cell_text))
                else:
                    pair.append("")
            rows.append(pair)
        vtbl = Table(rows, colWidths=[usable / 2, usable / 2])
        vtbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), ROW_ALT),
            ("BOX", (0, 0), (-1, -1), 0.5, BORDER_GRAY),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, BORDER_GRAY),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(vtbl)
        if major_vital_alerts:
            alert_html = "<b><font color='#BE123C'>MAJOR VITAL CHANGES / ALERTS:</font></b> " + escape("  •  ".join(major_vital_alerts))
            alert_tbl = Table([[Paragraph(alert_html, cell_text)]], colWidths=[usable])
            alert_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), MAJOR_BAND),
                ("LINEBEFORE", (0, 0), (0, -1), 3, RED),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            story.append(Spacer(1, 3))
            story.append(alert_tbl)

    # 4. Treatments Given & Verify Pending Interventions
    story.append(Paragraph("4. TREATMENTS GIVEN", sec_style))
    has_meds = bool(interventions["medication"])
    has_procs = bool(interventions["procedure"])
    if has_meds or has_procs:
        treat_rows = []
        for kind in ("medication", "procedure"):
            for e in sorted(interventions[kind], key=timeline_order):
                line = intervention_markup(e, capture_times.get(e.get("utterance_id")))
                treat_rows.append([Paragraph("•  " + line, cell_text)])
        ttbl = Table(treat_rows, colWidths=[usable])
        ttbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), INTERVENTION_BAND),
            ("LINEBEFORE", (0, 0), (0, -1), 3, TEAL),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(ttbl)
    else:
        story.append(Paragraph("None confirmed on scene.", small))

    review_interventions = [
        e for e in all_events
        if e["kind"] in INTERVENTION_HEADINGS and requires_review(e)
    ]
    if review_interventions:
        story.append(Paragraph("VERIFY PENDING INTERVENTIONS", amber_sec))
        rev_rows = [[Paragraph("•  " + escape(describe(e)), cell_text)] for e in review_interventions]
        rtbl = Table(rev_rows, colWidths=[usable])
        rtbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), REVIEW_BAND),
            ("LINEBEFORE", (0, 0), (0, -1), 3, AMBER),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(rtbl)

    # 5. Event Timeline (IST — Entire Timeline + Full User Narration + Automatic Major Highlights)
    inactive_utterances = {
        e.get("utterance_id")
        for e in record["events"]
        if e.get("utterance_id") and e["verification"] in {"deleted", "superseded", "rejected"}
    }
    active_utterances = {e.get("utterance_id") for e in all_events if e.get("utterance_id")}
    blocked_utterances = inactive_utterances - active_utterances

    events_by_utt: dict[str, list[dict]] = {}
    standalone_events: list[dict] = []
    for e in sorted(all_events, key=_event_sort_key):
        if e["kind"] == "device":
            continue
        uid = e.get("utterance_id")
        if uid:
            events_by_utt.setdefault(uid, []).append(e)
        else:
            standalone_events.append(e)

    timeline_entries: list[tuple[tuple, str, str, bool]] = []
    seen_uids: set[str] = set()

    for utt in record.get("utterances", []):
        uid = utt.get("id")
        if not uid or uid in blocked_utterances:
            continue
        seen_uids.add(uid)
        linked = events_by_utt.get(uid, [])
        raw_text = (utt.get("text") or "").strip()
        if not raw_text and linked:
            raw_text = linked[0].get("text", "")
        if not raw_text:
            continue
        t_ref = linked[0] if linked else {"clinical_time": utt.get("captured_at"), "created_at": utt.get("captured_at", "")}
        t_str = _short_event_time(t_ref, capture_times)
        s_key = _event_sort_key(linked[0]) if linked else (1, (1, 0, utt.get("captured_at", "")))
        is_major = any(_is_major_timeline_event(e) for e in linked)
        norm_raw = raw_text.rstrip(" .!?").casefold()
        structured_tags = []
        for e in linked:
            if (e["kind"] in {"medication", "procedure", "vital", "finding"}
                    and e.get("documentation_quality") in {"structured", "manual"}
                    and not _is_chatter_event(e)):
                tag_txt = (
                    f"{e['label'].capitalize()} denied [NONE]"
                    if e.get("assertion") == "negated"
                    else describe(e)
                )
                if tag_txt.rstrip(" .!?").casefold() != norm_raw:
                    structured_tags.append(tag_txt)
        summary_suffix = f"<br/><font color='#1D4ED8'><i>-> {escape(' | '.join(dict.fromkeys(structured_tags)))}</i></font>" if structured_tags else ""
        badge = "<b><font color='#BE123C'>[MAJOR]</font></b> " if is_major else ""
        timeline_entries.append((s_key, t_str, f"{badge}“{escape(raw_text)}”{summary_suffix}", is_major))

    for uid, linked in events_by_utt.items():
        if uid in seen_uids or uid in blocked_utterances:
            continue
        primary = sorted(linked, key=lambda e: (0 if e.get("documentation_quality") == "structured" else 1))[0]
        raw_text = (primary.get("text") or "").strip() or describe(primary)
        t_str = _short_event_time(primary, capture_times)
        is_major = any(_is_major_timeline_event(e) for e in linked)
        badge = "<b><font color='#BE123C'>[MAJOR]</font></b> " if is_major else ""
        timeline_entries.append((_event_sort_key(primary), t_str, f"{badge}{escape(raw_text)}", is_major))

    for e in standalone_events:
        if _is_chatter_event(e):
            continue
        t_str = _short_event_time(e, capture_times)
        is_major = _is_major_timeline_event(e)
        badge = "<b><font color='#BE123C'>[MAJOR]</font></b> " if is_major else ""
        timeline_entries.append((_event_sort_key(e), t_str, f"{badge}{escape(describe(e))}", is_major))

    if major_vital_alerts:
        last_dev = device[-1] if device else (spoken_vitals[-1] if spoken_vitals else None)
        t_v = _short_event_time(last_dev, capture_times) if last_dev else _short_clock(generated_at, include_seconds=True)
        v_key = _event_sort_key(last_dev) if last_dev else (1, (1, 0, generated_at))
        for alert in major_vital_alerts:
            timeline_entries.append((v_key, t_v, f"<b><font color='#BE123C'>[MAJOR VITAL]</font></b> {escape(alert)}", True))

    timeline_entries.sort(key=lambda item: item[0])

    if timeline_entries:
        story.append(Paragraph("5. EVENT TIMELINE (IST)", sec_style))
        tl_rows = []
        tl_styles = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LINEBELOW", (0, 0), (-1, -1), 0.35, BORDER_GRAY),
        ]
        for row_idx, (_sk, t_str, html_desc, is_major) in enumerate(timeline_entries):
            tl_rows.append([Paragraph(escape(t_str), cell_time), Paragraph(html_desc, cell_text)])
            if is_major:
                tl_styles.append(("BACKGROUND", (0, row_idx), (-1, row_idx), MAJOR_BAND))
                tl_styles.append(("LINEBEFORE", (0, row_idx), (0, row_idx), 3, RED))
            elif row_idx % 2 == 1:
                tl_styles.append(("BACKGROUND", (0, row_idx), (-1, row_idx), ROW_ALT))
        tl_tbl = Table(tl_rows, colWidths=[116, usable - 116], repeatRows=0)
        tl_tbl.setStyle(TableStyle(tl_styles))
        story.append(tl_tbl)

    if pending:
        unresolved = Counter(field.replace("_", " ") for e in pending for field in e["unresolved"])
        bits = [f"{len(pending)} pending review"]
        if unresolved:
            bits.append("missing fields: " + ", ".join(f"{k} ({v})" for k, v in sorted(unresolved.items())))
        story.append(Spacer(1, 6))
        story.append(Paragraph("Review note: " + escape(" • ".join(bits)), small))

    gen_ist = _short_clock(generated_at, include_year=True)

    def footer(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setStrokeColor(BORDER_GRAY)
        canvas_obj.line(margin, 38, width - margin, 38)
        canvas_obj.setFillColor(GRAY)
        canvas_obj.setFont("Helvetica", 8)
        canvas_obj.drawString(margin, 24, f"Case {report_id[:8]}   •   Generated {gen_ist}")
        canvas_obj.drawRightString(width - margin, 24, f"Page {doc_obj.page}")
        canvas_obj.restoreState()

    SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=26,
        bottomMargin=48,
        title="Ambulance Handover",
    ).build(story, onFirstPage=footer, onLaterPages=footer)

    return len(device) > 2 or len(timeline_entries) > 8 or bool(all_events)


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
        elif kind in {"finding", "observation", "vital"} and assertion in {"reported", "present", "observed", "negated"}:
            resource = {**common, "resourceType": "Observation", "status": "final",
                        "code": {"text": event["label"]}, "encounter": {"reference": encounter_url},
                        "valueString": describe(event)}
            if assertion == "negated":
                resource["interpretation"] = [{"coding": [{"code": "NEG", "display": "Negated / Absent"}]}]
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
