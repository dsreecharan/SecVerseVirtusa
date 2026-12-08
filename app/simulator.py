from __future__ import annotations

from uuid import uuid4

from app.storage import utc_now

DEVICE = "SecVerse simulated monitor"
SCENARIO = (
    (103, 96, 24, "126/82", 36.7, 112),
    (101, 96, 23, "124/80", 36.7, 111),
    (99, 97, 22, "123/80", 36.8, 112),
    (99, 97, 22, "124/81", 36.8, 112),
    (97, 97, 21, "122/80", 36.8, 111),
)
LABELS = (("Heart rate", "bpm"), ("SpO2", "%"), ("Respiratory rate", "breaths/min"),
          ("Blood pressure", "mmHg"), ("Temperature", "C"), ("Blood glucose", "mg/dL"))


def measurements(step: int) -> list[dict]:
    values = SCENARIO[min(step, len(SCENARIO) - 1)]
    measured_at = utc_now()
    valid = step != 2
    rows = []
    for index, ((label, unit), value) in enumerate(zip(LABELS, values)):
        if index >= 3 and step % 3:
            continue
        if index == 1 and not valid:
            value = None
        rows.append({
            "id": str(uuid4()), "kind": "device", "label": label, "text": "Synthetic scenario sample",
            "assertion": "simulated", "fields": {"value": value, "unit": unit},
            "simulation": {"device": DEVICE, "scenario": "transport-demo", "sequence": step,
                           "valid": value is not None, "signal_quality": "weak" if value is None else "normal"},
            "clinical_time": measured_at, "time_source": "simulated_device_clock",
            "received_at": utc_now(), "created_at": utc_now(), "confirmed_at": None,
            "utterance_id": None, "unresolved": [], "verification": "simulated", "version": 1,
            "extraction_method": "scenario table",
        })
    return rows
