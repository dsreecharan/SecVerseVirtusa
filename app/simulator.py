from __future__ import annotations

from uuid import uuid4

from app.storage import utc_now

DEVICE = "SecVerse simulated monitor"
SCENARIOS = {
    "transport-demo": (
        (103, 96, 24, "126/82", 36.7, 112),
        (101, 96, 23, "124/80", 36.7, 111),
        (99, None, 22, "123/80", 36.8, 112),
        (99, 97, 22, "124/81", 36.8, 112),
        (97, 97, 21, "122/80", 36.8, 111),
    ),
    "stable-transfer": (
        (82, 98, 17, "118/76", 36.7, 102),
        (82, 98, 17, "118/76", 36.7, 102),
        (83, 98, 17, "119/77", 36.7, 103),
        (82, 99, 16, "118/76", 36.7, 102),
    ),
    "changing-readings": (
        (97, 97, 21, "124/82", 36.6, 105),
        (101, 96, 23, "123/81", 36.6, 105),
        (108, None, 25, "117/75", 36.7, 106),
        (112, 94, 27, "115/74", 36.7, 107),
        (109, 95, 24, "116/75", 36.7, 107),
    ),
}
LABELS = (("Heart rate", "bpm"), ("SpO2", "%"), ("Respiratory rate", "breaths/min"),
          ("Blood pressure", "mmHg"), ("Temperature", "C"), ("Blood glucose", "mg/dL"))


def measurements(step: int, scenario: str = "transport-demo") -> list[dict]:
    trajectory = SCENARIOS[scenario]
    values = trajectory[min(step, len(trajectory) - 1)]
    measured_at = utc_now()
    rows = []
    for index, ((label, unit), value) in enumerate(zip(LABELS, values)):
        if index >= 3 and step % 3:
            continue
        rows.append({
            "id": str(uuid4()), "kind": "device", "label": label, "text": "Synthetic scenario sample",
            "assertion": "simulated", "fields": {"value": value, "unit": unit},
            "simulation": {"device": DEVICE, "scenario": scenario, "sequence": step,
                           "valid": value is not None, "signal_quality": "weak" if value is None else "normal"},
            "clinical_time": measured_at, "time_source": "simulated_device_clock",
            "received_at": utc_now(), "created_at": utc_now(), "confirmed_at": None,
            "utterance_id": None, "unresolved": [], "verification": "simulated", "version": 1,
            "extraction_method": "scenario table",
        })
    return rows
